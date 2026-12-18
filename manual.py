import os
import sys  
import json
from dotenv import load_dotenv
from api_client import HotelAPIClient

load_dotenv()
client = HotelAPIClient(
    os.getenv("BASE_URL", "https://ai-interview.azzurrohotels.com/api/hotel/v1"),
    os.getenv("API_KEY", ""),
)

cmd = sys.argv[1] if len(sys.argv) > 1 else "help"

if cmd == "rooms":
    print(json.dumps(client.get_rooms(), indent=2))
elif cmd == "bookings":
    print(json.dumps(client.get_bookings(), indent=2))
elif cmd == "assign":
    # python manual.py assign <booking_id> <room>
    room = int(sys.argv[3]) if sys.argv[3].isdigit() else sys.argv[3]
    print(client.assign(sys.argv[2], room))
elif cmd == "clean":
    room = int(sys.argv[2]) if sys.argv[2].isdigit() else sys.argv[2]
    print(client.clean(room))
elif cmd == "repair":
    room = int(sys.argv[2]) if sys.argv[2].isdigit() else sys.argv[2]
    print(client.repair(room))
else:
    print("Usage: python manual.py [rooms|bookings|assign <bid> <room>|clean <room>|repair <room>]")