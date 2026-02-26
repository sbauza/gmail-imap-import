import json
import webbrowser
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]

def main():
    flow = InstalledAppFlow.from_client_secrets_file(
        "/data/credentials.json",
        scopes=SCOPES,
    )

    # Génère URL d'autorisation
    auth_url, _ = flow.authorization_url(
        prompt="consent",
        access_type="offline",
        include_granted_scopes="true",
    )

    print("\n==== GOOGLE AUTH REQUIRED ====\n")
    print("1) Ouvre cette URL dans ton navigateur :\n")
    print(auth_url)
    print("\n2) Connecte-toi et autorise l'accès.")
    print("3) Copie le 'code' affiché par Google et colle-le ici.\n")

    code = input("Paste authorization code here: ").strip()

    # Échange code -> token
    flow.fetch_token(code=code)

    creds = flow.credentials

    with open("/data/token.json", "w") as f:
        json.dump(
            {
                "token": creds.token,
                "refresh_token": creds.refresh_token,
                "token_uri": creds.token_uri,
                "client_id": creds.client_id,
                "client_secret": creds.client_secret,
                "scopes": creds.scopes,
            },
            f,
        )

    print("\nOK: token.json généré dans /data/token.json")

if __name__ == "__main__":
    main()

