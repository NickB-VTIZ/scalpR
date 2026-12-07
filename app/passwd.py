"""Stel het wachtwoord van de webinterface in, los van .env.

  sudo docker exec -it scalpr python passwd.py

Wordt gehasht (scrypt) opgeslagen in /data/auth.json en heeft voorrang op UI_PASSWORD.
"""
import getpass
import sys

from auth import set_password

pw = getpass.getpass("Nieuw wachtwoord (min. 10 tekens): ")
if len(pw) < 10:
    sys.exit("Te kort.")
if getpass.getpass("Nog eens: ") != pw:
    sys.exit("Komt niet overeen.")
set_password(pw)
print("Opgeslagen. Je kunt meteen inloggen (geen herstart nodig).")
