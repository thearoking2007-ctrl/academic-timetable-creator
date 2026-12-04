import json
import os

try:
    from firebase_admin import firestore
except ImportError:
    pass

def get_db_client():
    try:
        return firestore.client()
    except Exception:
        return None

def load_db(school_id="default"):
    """Load the state for a specific school_id from Firestore."""
    client = get_db_client()
    if not client:
        return {}
    try:
        doc = client.collection('school_states').document(str(school_id)).get()
        if doc.exists:
            return json.loads(doc.to_dict().get('payload', '{}'))
    except Exception as e:
        print(f"[db] Warning: failed to load {school_id}: {e}")
    return {}

def load_all_dbs():
    """Load all tenant databases from Firestore into memory. Returns {school_id: state}."""
    states = {}
    client = get_db_client()
    if client:
        try:
            docs = client.collection('school_states').stream()
            for doc in docs:
                states[doc.id] = json.loads(doc.to_dict().get('payload', '{}'))
        except Exception as e:
            print(f"[db] Warning: failed to load all dbs: {e}")
    
    if 'default' not in states:
        states['default'] = {}
    return states

def save_db(data, school_id="default"):
    """Atomically persist the state to Firestore."""
    client = get_db_client()
    if not client:
        return
    try:
        client.collection('school_states').document(str(school_id)).set({
            'payload': json.dumps(data)
        })
    except Exception as e:
        print(f"[db] Error saving database {school_id}: {e}")

def clear_db(school_id=None):
    """Delete a specific db from Firestore, or all if school_id is None."""
    client = get_db_client()
    if not client:
        return
    try:
        if school_id:
            client.collection('school_states').document(str(school_id)).delete()
            print(f"[db] {school_id} deleted")
        else:
            docs = client.collection('school_states').stream()
            for doc in docs:
                doc.reference.delete()
    except Exception:
        pass
