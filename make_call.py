import os
from twilio.rest import Client
from dotenv import load_dotenv

load_dotenv()

account_sid = os.getenv('TWILIO_ACCOUNT_SID')
auth_token = os.getenv('TWILIO_AUTH_TOKEN')
client = Client(account_sid, auth_token)

# आपका Twilio नंबर (जिससे कॉल आएगी)
from_number = '+12184299115'

# आपका भारतीय मोबाइल नंबर (जिस पर कॉल आनी है, +91 के साथ)
to_number = '+919905234866' # <--- यहाँ अपना नंबर डालें

# आपका चालू ngrok URL
ngrok_url = 'https://aliens-resubmit-primp.ngrok-free.dev' # <--- यहाँ ngrok URL डालें

try:
    call = client.calls.create(
        
        to=to_number,
        from_=from_number,
        url=f"{ngrok_url}/twilio"
    )
    print(f"कॉल लगा दी गई है! थोड़ी देर में आपके फ़ोन की घंटी बजेगी। (Call SID: {call.sid})")
except Exception as e:
    print(f"कॉल लगाने में एरर आया: {e}")
