"""
Fix USTP Oroquieta City Campus coordinates in Firestore.
Updates companies/Jp05dmNsvCB5RinJSod3 with the correct GPS coordinates
and a generous radius so students can check in from anywhere on campus.
"""
import firebase_admin
from firebase_admin import credentials, firestore

SERVICE_ACCOUNT_KEY = 'C:/Users/ADMIN/trackit_secrets/trackit-system-3fcdd-firebase-adminsdk-fbsvc-067346649f.json'
COMPANY_DOC_ID = 'Jp05dmNsvCB5RinJSod3'

def main():
    cred = credentials.Certificate(SERVICE_ACCOUNT_KEY)
    firebase_admin.initialize_app(cred)
    db = firestore.client()

    ref = db.collection('companies').document(COMPANY_DOC_ID)
    snapshot = ref.get()
    if snapshot.exists:
        print(f'[INFO] Found document companies/{COMPANY_DOC_ID}')
        data = snapshot.to_dict()
        print(f'[BEFORE] latitude={data.get("latitude")}, longitude={data.get("longitude")}, gpsRadius={data.get("gpsRadius")}')
    else:
        print(f'[WARN] Document companies/{COMPANY_DOC_ID} does not exist — it will be created.')

    update_data = {
        'latitude': 8.49831,
        'longitude': 123.78678,
        'gpsRadius': 5000,
    }
    ref.set(update_data, merge=True)

    # Confirm the update
    updated = ref.get().to_dict()
    print(f'[AFTER]  latitude={updated.get("latitude")}, longitude={updated.get("longitude")}, gpsRadius={updated.get("gpsRadius")}')
    print('[OK] Firestore update complete.')

if __name__ == '__main__':
    main()
