# Academic Timetable Creator (Cloud Firestore / Render Edition)

Flask + Socket.IO timetable generator and staff portal with Android WebView companion app (`StaffPortalApp`).

## Configuration
1. Copy `.env.example` to `.env` and set `SECRET_KEY`, `SMTP_SENDER`, and `SMTP_APP_PASSWORD`.
2. Provide your own `firebase-adminsdk.json` (excluded from Git) and `StaffPortalApp/app/google-services.json` if using Firebase features.

## Deployment
- **Static Staff App (`firebase_staff_app/`):** Deploy directly on Vercel.
- **Full Flask-SocketIO Backend:** Deploy on Render/Railway using `gunicorn` (or run `python server.py` locally).

## Android APK
Prebuilt debug APK: [`releases/StaffPortalApp-debug.apk`](releases/StaffPortalApp-debug.apk)