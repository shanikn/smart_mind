"""Firebase's public *client* config, the same as mobile/src/config/firebase.ts.
It's public by design (it ships inside the app and every web page that signs
in). The /connect page (mcp_connect.py) uses it to sign the user in.
Never put a server key (Maps, Firebase admin) here."""

FIREBASE_WEB_CONFIG = {
    "apiKey": "AIzaSyDgrgIoFNp9N2jd7lJsg3i1xgaZoGCM6SE",
    "authDomain": "focusedcontext.firebaseapp.com",
    "projectId": "focusedcontext",
    "appId": "1:161204310551:web:526ce4ef48376749e5c252",
}
