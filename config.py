import os
from dotenv import load_dotenv

load_dotenv(override=True)

SERVICE_NOW_URL = "https://tshuservicedeskdev2.service-now.com"


SOLVED_BY_VALUE = "0"
RESPONSIBILITY_VALUE = "0"
RESOLUTION_CODE_VALUE = "0"
RESOLUTION_NOTES = "Automata teszt futtatás"

CURRENT_ENV = os.getenv("SOM_ENV", "dev1")

MONGO_URIS = {
    "dev1": os.getenv("DEV1_MONGO_URI"),
    "dev2": os.getenv("DEV2_MONGO_URI"),
}

MONGO_URI = MONGO_URIS.get(CURRENT_ENV)

if not MONGO_URI:
    raise ValueError(f"Nincs Mongo URI beállítva ehhez: {CURRENT_ENV}")
