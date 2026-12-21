"""A lancer UNE fois sur ton ordinateur.
Se connecte a Garmin, sauvegarde les jetons, puis affiche une longue chaine
a copier dans le secret GitHub GARMIN_TOKENS."""
import base64, os, pathlib
from getpass import getpass
from garminconnect import Garmin

TOKEN_DIR = pathlib.Path.home() / ".garminconnect"

email = input("Email Garmin : ").strip()
password = getpass("Mot de passe Garmin (rien ne s'affiche, c'est normal) : ")
g = Garmin(email, password, prompt_mfa=lambda: input("Code MFA : "))
g.login(str(TOKEN_DIR))
print("\nConnexion OK :", g.get_full_name())

files = list(TOKEN_DIR.glob("*.json"))
if not files:
    raise SystemExit(f"Aucun fichier de jeton trouve dans {TOKEN_DIR}")
token_file = max(files, key=lambda p: p.stat().st_mtime)
blob = base64.b64encode(token_file.read_bytes()).decode()
print(f"\nFichier de jeton : {token_file.name}")
print("\n===== COPIE TOUT CE QUI SUIT (une seule ligne) =====\n")
print(token_file.name + "|" + blob)
print("\n===== FIN =====")
