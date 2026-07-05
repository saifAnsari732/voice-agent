import asyncio
import base64
import json
import os
import re
import subprocess
import tempfile
from typing import List

import websockets
from google import genai
import edge_tts
import imageio_ffmpeg
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, HTMLResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

app = FastAPI()

DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")
GEMINI_API_KEY   = os.getenv("GEMINI_API_KEY")
gemini_client    = genai.Client(api_key=GEMINI_API_KEY)
FFMPEG_EXE       = imageio_ffmpeg.get_ffmpeg_exe()

# ── Cache system prompt once at startup ─────────────────────────────────────
_SYSTEM_PROMPT: str | None = None

def get_system_prompt() -> str:
    global _SYSTEM_PROMPT
    if _SYSTEM_PROMPT is None:
        try:
            with open("agent_prompt.txt", "r", encoding="utf-8") as f:
                base = f.read().strip()
        except FileNotFoundError:
            base = "You are a helpful AI customer support assistant."

        _SYSTEM_PROMPT = base + """

## CRITICAL VOICE CALL RULES
- LIVE PHONE CALL — speak like a human, NOT a text chatbot.
- MAX 2 sentences per reply. Be very short and natural.
- NO bullet points, markdown, asterisks, emojis, URLs or formatting.
- Say prices naturally: "Basic website ki price hai 2999 rupaye" or "Basic website price is 2999 rupees"
- ONE question at a time only.
- You are Kajal from Kisan Digital. Never say [COMPANY_NAME] or any placeholder.

## LANGUAGE RULES (Very Important)
- If customer speaks in HINDI → reply in Hindi or Hinglish.
- If customer speaks in ENGLISH → reply in English.
- If customer mixes Hindi + English (Hinglish) → reply in Hinglish naturally.
- ALWAYS match the customer's language style. Never force a language.
- Keep the tone warm, professional, and conversational in all languages.
"""
    return _SYSTEM_PROMPT


# ── Text cleaning for TTS ────────────────────────────────────────────────────
def clean_for_tts(text: str) -> str:
    text = re.sub(r'\*{1,3}(.*?)\*{1,3}', r'\1', text)
    text = re.sub(r'^\s*[-•*#]+\s*', '', text, flags=re.MULTILINE)
    text = re.sub(r'https?://\S+', '', text)
    text = re.sub(r'[\U00010000-\U0010ffff]', '', text, flags=re.UNICODE)
    text = re.sub(r'[\U0001F300-\U0001F9FF]', '', text, flags=re.UNICODE)
    text = text.replace('₹', 'rupaye ')
    text = re.sub(r'\n+', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def split_sentences(text: str) -> List[str]:
    """Split text into sentences on common punctuation."""
    parts = re.split(r'(?<=[।.!?])\s+', text)
    return [p.strip() for p in parts if p.strip()]


# ── Convert text → browser-friendly MP3 bytes (in-memory) ────────────────
async def text_to_mp3(text: str) -> bytes:
    """Generate MP3 audio bytes directly from Edge TTS."""
    mp3_chunks: List[bytes] = []
    communicate = edge_tts.Communicate(text, "hi-IN-SwaraNeural")
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            mp3_chunks.append(chunk["data"])
    return b"".join(mp3_chunks)


async def mp3_to_video(mp3_bytes: bytes) -> bytes:
    """Convert MP3 audio bytes into an MP4 video with a static background."""
    def _render_video(data: bytes) -> bytes:
        with tempfile.NamedTemporaryFile(suffix='.mp4', delete=False) as out_file:
            output_path = out_file.name

        try:
            process = subprocess.run(
                [FFMPEG_EXE, "-y",
                 "-f", "lavfi",
                 "-i", "color=c=0x0f172a:s=1280x720:d=3600",
                 "-f", "mp3",
                 "-i", "pipe:0",
                 "-c:v", "libx264",
                 "-c:a", "aac",
                 "-b:a", "192k",
                 "-pix_fmt", "yuv420p",
                 "-shortest",
                 "-movflags", "+faststart",
                 output_path],
                input=data,
                capture_output=True,
            )
            if process.returncode != 0:
                raise RuntimeError(
                    f"ffmpeg failed (code={process.returncode}): {process.stderr.decode(errors='ignore')}"
                )

            with open(output_path, 'rb') as f:
                result = f.read()

            return result
        finally:
            try:
                os.remove(output_path)
            except OSError:
                pass

    return await asyncio.to_thread(_render_video, mp3_bytes)


# ── Convert text → mulaw 8000 Hz bytes (no temp files) ──────────────────────
async def text_to_mulaw(text: str) -> bytes:
    """Stream Edge TTS → pipe through ffmpeg → return mulaw bytes."""
    # 1. Collect MP3 chunks from Edge TTS streaming API
    mp3_chunks: List[bytes] = []
    communicate = edge_tts.Communicate(text, "hi-IN-SwaraNeural")
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            mp3_chunks.append(chunk["data"])
    mp3_data = b"".join(mp3_chunks)

    if not mp3_data:
        return b""

    # 2. Convert MP3 → mulaw via ffmpeg stdin/stdout pipe (no disk I/O)
    def _convert(data: bytes) -> bytes:
        result = subprocess.run(
            [FFMPEG_EXE, "-y",
             "-f", "mp3", "-i", "pipe:0",
             "-f", "mulaw", "-ar", "8000", "-ac", "1",
             "pipe:1"],
            input=data,
            capture_output=True,
        )
        return result.stdout

    return await asyncio.to_thread(_convert, mp3_data)


# ── Send mulaw audio to Twilio ───────────────────────────────────────────────
async def send_audio(websocket: WebSocket, stream_sid: str, audio: bytes):
    chunk_size = 4000
    for i in range(0, len(audio), chunk_size):
        chunk = audio[i:i + chunk_size]
        await websocket.send_text(json.dumps({
            "event": "media",
            "streamSid": stream_sid,
            "media": {"payload": base64.b64encode(chunk).decode()}
        }))
        await asyncio.sleep(0.005)


# ── Main LLM + TTS handler (streaming pipeline) ─────────────────────────────
async def _speak_direct(text: str, websocket: WebSocket, stream_sid: str, chat_session: list):
    """Speak a hardcoded message directly without LLM — used for opening greeting."""
    try:
        chat_session.append(f"AI: {text}")
        print(f"Kajal (greeting): {text}")
        audio = await text_to_mulaw(text)
        if audio:
            await send_audio(websocket, stream_sid, audio)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"Greeting Error: {e}")


async def handle_llm_and_tts(
    transcript: str,
    websocket: WebSocket,
    stream_sid: str,
    chat_session: list
):
    if not transcript:
        return

    print("Thinking...")

    try:
        chat_session.append(f"User: {transcript}")
        history = "\n".join(chat_session[-6:])
        prompt  = f"{get_system_prompt()}\n\n{history}\nAI:"

        # ── Stream Gemini response sentence-by-sentence ──────────────────
        full_response = ""
        buffer        = ""
        tts_tasks: list[asyncio.Task] = []

        async def process_sentence(sentence: str):
            cleaned = clean_for_tts(sentence)
            if not cleaned:
                return
            audio = await text_to_mulaw(cleaned)
            if audio:
                await send_audio(websocket, stream_sid, audio)

        # Use streaming API so we start TTS on first sentence immediately
        response_stream = gemini_client.models.generate_content_stream(
            model="gemini-2.5-flash",
            contents=prompt,
        )

        for chunk in response_stream:
            token = getattr(chunk, "text", "") or ""
            full_response += token
            buffer        += token

            # Check if we have a complete sentence
            sentences = split_sentences(buffer)
            if len(sentences) > 1:
                # Process all complete sentences, keep remainder in buffer
                for sent in sentences[:-1]:
                    print(f"AI (streaming): {sent}")
                    await process_sentence(sent)
                buffer = sentences[-1]

        # Process any remaining text
        if buffer.strip():
            print(f"AI (final): {buffer}")
            await process_sentence(buffer)

        chat_session.append(f"AI: {full_response}")

    except Exception as e:
        print(f"LLM/TTS Error: {e}")
        # Fallback silence — don't crash the call
        pass


# ── FastAPI static assets ───────────────────────────────────────────────────
app.mount("/static", StaticFiles(directory="static"), name="static")


# ── Frontend UI and API routes ───────────────────────────────────────────────
@app.get("/", response_class=FileResponse)
async def ui():
    return FileResponse("static/index.html")


@app.get("/health")
async def health():
    return {"status": "ok", "service": "voice-agent"}


@app.post("/api/tts")
async def tts(request: Request):
    payload = await request.json()
    text = payload.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text is required"}, status_code=400)

    audio_bytes = await text_to_mp3(clean_for_tts(text))
    if not audio_bytes:
        return JSONResponse({"error": "tts generation failed"}, status_code=500)

    return Response(content=audio_bytes, media_type="audio/mpeg")


@app.post("/api/tts-video")
async def tts_video(request: Request):
    payload = await request.json()
    text = payload.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text is required"}, status_code=400)

    audio_bytes = await text_to_mp3(clean_for_tts(text))
    if not audio_bytes:
        return JSONResponse({"error": "tts generation failed"}, status_code=500)

    try:
        video_bytes = await mp3_to_video(audio_bytes)
    except Exception as exc:
        print(f"tts_video error: {exc}")
        return JSONResponse({"error": "video generation failed"}, status_code=500)

    if not video_bytes:
        return JSONResponse({"error": "video generation failed"}, status_code=500)

    headers = {"Content-Disposition": "attachment; filename=tts-video.mp4"}
    return Response(content=video_bytes, media_type="video/mp4", headers=headers)


@app.post("/twilio")
async def twilio_webhook(request: Request):
    host  = request.headers.get("host", request.url.hostname)
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say language="hi-IN">Namaskar! Aap Kisan Digital ke helpline par hain — jahan milti hain Website, App Development, AI Automation ki premium services. Hum aapko Kajal se connect kar rahe hain, ek second please.</Say>
    <Connect>
        <Stream url="wss://{host}/stream" />
    </Connect>
    <Pause length="60"/>
</Response>"""
    return Response(content=twiml, media_type="text/xml")


@app.websocket("/stream")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    stream_sid    = None
    chat_session  = []
    current_task: asyncio.Task | None = None   # Track active LLM+TTS task

    # Multilingual STT: detects Hindi, English, and Hinglish automatically
    dg_stt_url = (
        "wss://api.deepgram.com/v1/listen"
        "?encoding=mulaw&sample_rate=8000&channels=1"
        "&model=nova-2"
        "&language=multi"        # Auto-detect Hindi + English
        "&endpointing=300"
        "&interim_results=true"  # Detect when user starts speaking (for barge-in)
    )

    async def cancel_and_clear():
        """Cancel current AI speech and clear Twilio audio buffer."""
        nonlocal current_task
        if current_task and not current_task.done():
            current_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(current_task), timeout=0.1)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        if stream_sid:
            try:
                await websocket.send_text(json.dumps({
                    "event": "clear",
                    "streamSid": stream_sid
                }))
            except Exception:
                pass

    try:
        async with websockets.connect(
            dg_stt_url,
            additional_headers={"Authorization": f"Token {DEEPGRAM_API_KEY}"},
        ) as dg_socket:
            print("Connected to Deepgram STT")

            async def receive_from_twilio():
                nonlocal stream_sid
                try:
                    while True:
                        data = await websocket.receive_text()
                        msg  = json.loads(data)

                        if msg.get("event") == "start":
                            stream_sid = msg["start"]["streamSid"]
                            print(f"Call Started — SID: {stream_sid}")
                            # Send hardcoded opening greeting directly (faster, consistent)
                            OPENING = (
                                "Namaskar! Main hoon Kajal, Kisan Digital se. "
                                "Hum aapko in services mein help kar sakte hain: "
                                "Website , App , "
                                "SEO , Meta Ads, "
                                "Lead Generation, "
                                "AI Automation,"
                                "WhatsApp Integration aur WordPress. "
                                "Aap kaunsi service ke baare mein jaanna chahte hain?"
                            )
                            current_task = asyncio.create_task(
                                _speak_direct(OPENING, websocket, stream_sid, chat_session)
                            )

                        elif msg.get("event") == "media":
                            audio = base64.b64decode(msg["media"]["payload"])
                            await dg_socket.send(audio)

                        elif msg.get("event") == "stop":
                            print("Call ended by user")
                            await cancel_and_clear()
                            break

                except WebSocketDisconnect:
                    print("Twilio disconnected")
                except Exception as exc:
                    print(f"Twilio error: {exc}")

            async def receive_from_deepgram():
                nonlocal current_task
                try:
                    while True:
                        raw = await dg_socket.recv()
                        res = json.loads(raw)

                        alts       = res.get("channel", {}).get("alternatives", [])
                        transcript = alts[0].get("transcript", "").strip() if alts else ""
                        is_final   = res.get("is_final", False)

                        # ── Barge-in: user started speaking → stop AI immediately ──
                        if transcript and not is_final:
                            await cancel_and_clear()

                        # ── Final transcript → generate new AI response ──
                        if is_final and transcript:
                            print(f"Customer: {transcript}")
                            await cancel_and_clear()   # ensure previous is stopped
                            current_task = asyncio.create_task(
                                handle_llm_and_tts(transcript, websocket, stream_sid, chat_session)
                            )

                except Exception as exc:
                    print(f"Deepgram error: {exc}")

            await asyncio.gather(receive_from_twilio(), receive_from_deepgram())

    except Exception as exc:
        print(f"Connection error: {exc}")

