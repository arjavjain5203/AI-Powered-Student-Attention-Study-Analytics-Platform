from datetime import timedelta

from app.services.visual import candidate_visual_event, summarize_visual_window
from test_api import client, register


def test_visual_scoring_and_missing_quality():
    assert summarize_visual_window(20, 20, 20, 20)["visual_signal_index"] == 100
    assert summarize_visual_window(20, 20, 0, 0)["visual_signal_index"] == 0
    assert summarize_visual_window(20, 8, 8, 8)["visual_signal_index"] is None
    assert summarize_visual_window(20, 8, 8, 8)["sample_coverage"] == 0.4
    assert summarize_visual_window(20, 10, 10, 5)["visual_signal_index"] == 70
    assert candidate_visual_event(20, 2, 0, "usable") == "face_not_visible"
    assert candidate_visual_event(20, 18, 2, "usable") == "head_not_forward"
    assert candidate_visual_event(20, 0, 0, "insufficient") is None
    assert candidate_visual_event(20, 18, 17, "usable") is None


def test_prompt_visual_warning_pauses_session_and_preserves_ownership(client):
    a = register(client, "events@example.com")
    b = register(client, "events-other@example.com")
    sid = client.post("/api/sessions", headers=a, json={"subject": "History", "camera_required": True}).json()["id"]
    url = f"/api/sessions/{sid}"
    face = {"category": "face_not_visible", "algorithm_version": "face-presence-head-orientation-v1"}
    phone = {"category": "phone_visible", "algorithm_version": "mediapipe-efficientdet-lite0-v1"}
    assert client.post(f"{url}/visual-events", headers=a, json=face).status_code == 409
    assert client.post(f"{url}/visual-consent", headers=a).status_code == 200
    assert client.post(f"{url}/activate", headers=a).status_code == 200
    assert client.post(f"{url}/visual-events", headers=b, json=face).status_code == 404
    assert client.post(f"{url}/visual-events", headers=a, json={**face, "category": "phone_visible"}).status_code == 422
    warning = client.post(f"{url}/visual-events", headers=a, json=face)
    assert warning.status_code == 201, warning.text
    assert warning.json()["session"]["status"] == "paused"
    from bson import ObjectId
    from app.main import get_db
    stored = client.app.dependency_overrides[get_db]().sessions.find_one({"_id": ObjectId(sid)})
    assert len(stored["active_intervals"]) == 1
    assert client.get(url, headers=a).json()["status"] == "paused"
    assert client.post(f"{url}/visual-events", headers=a, json=face).status_code == 409
    assert len(client.get(f"{url}/visual-events", headers=a).json()) == 1
    assert client.get(f"{url}/visual-events", headers=b).status_code == 404
    assert client.post(f"{url}/visual-consent", headers=a).status_code == 200
    assert client.post(f"{url}/status/resume", headers=a).status_code == 200
    assert client.post(f"{url}/visual-events", headers=a, json=phone).status_code == 201
    stored = client.app.dependency_overrides[get_db]().sessions.find_one({"_id": ObjectId(sid)})
    assert len(stored["active_intervals"]) == 2
    assert client.post(f"{url}/false-alarms", headers=a, data={"category": "phone_visible"}).status_code == 201
    assert len(client.get(f"{url}/visual-events", headers=a).json()) == 2
    assert client.delete(f"{url}/visual-records", headers=a).json()["deleted_event_count"] == 2


def test_face_absence_closes_interval_and_allows_camera_return(client):
    from bson import ObjectId
    from app.main import get_db, utcnow

    owner = register(client, "presence-owner@example.com")
    other = register(client, "presence-other@example.com")
    sid = client.post("/api/sessions", headers=owner,
                      json={"subject": "Biology", "camera_required": True}).json()["id"]
    url = f"/api/sessions/{sid}"
    payload = {"algorithm_version": "face-presence-head-orientation-v1", "observed_absence_ms": 1000}
    assert client.post(f"{url}/face-absence", headers=owner, json=payload).status_code == 409
    assert client.post(f"{url}/visual-consent", headers=owner).status_code == 200
    assert client.post(f"{url}/activate", headers=owner).status_code == 200
    assert client.post(f"{url}/face-absence", headers=other, json=payload).status_code == 404
    assert client.post(f"{url}/face-absence", headers=owner,
                       json={**payload, "observed_absence_ms": 1501}).status_code == 422
    assert client.post(f"{url}/face-absence", headers=owner,
                       json={**payload, "algorithm_version": "wrong"}).status_code == 422
    db = client.app.dependency_overrides[get_db]()
    db.sessions.update_one({"_id": ObjectId(sid)}, {"$set": {"active_since": utcnow() - timedelta(seconds=10)}})
    absence = client.post(f"{url}/face-absence", headers=owner, json=payload)
    assert absence.status_code == 201, absence.text
    assert absence.json()["session"]["status"] == "paused"
    assert absence.json()["session"]["pause_reason"] == "face_absent"
    stored = db.sessions.find_one({"_id": ObjectId(sid)})
    assert 8 <= stored["active_seconds"] <= 10
    assert len(stored["active_intervals"]) == 1
    assert 0.5 <= (utcnow() - stored["active_intervals"][0]["ended_at"]).total_seconds() <= 1.5
    assert len(client.get(f"{url}/visual-events", headers=owner).json()) == 1
    assert client.post(f"{url}/face-absence", headers=owner, json=payload).status_code == 409
    assert client.post(f"{url}/false-alarms", headers=owner,
                       data={"category": "face_not_visible"}).status_code == 201
    assert client.post(f"{url}/visual-consent", headers=owner).status_code == 200
    resumed = client.post(f"{url}/status/resume", headers=owner)
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "active"
    assert resumed.json()["pause_reason"] is None
    assert client.post(f"{url}/status/pause", headers=owner).json()["pause_reason"] == "manual"
    assert len(db.sessions.find_one({"_id": ObjectId(sid)})["active_intervals"]) == 2


def test_visual_consent_validation_ownership_expiry_and_deletion(client):
    a = register(client, "visual-a@example.com")
    b = register(client, "visual-b@example.com")
    sid = client.post("/api/sessions", headers=a, json={"subject": "Calculus"}).json()["id"]
    url = f"/api/sessions/{sid}"
    payload = {"algorithm_version": "face-presence-head-orientation-v1", "total_samples": 20,
               "valid_samples": 20, "face_samples": 18, "forward_samples": 12}
    assert client.post(f"{url}/visual-records", headers=a, json=payload).status_code == 409


    assert client.post(f"{url}/visual-consent", headers=b).status_code == 404
    assert client.post(f"{url}/visual-consent", headers=a).status_code == 200
    assert client.post(f"{url}/visual-records", headers=b, json=payload).status_code == 404
    assert client.post(f"{url}/visual-records", headers=a, json={**payload, "visual_attention_score": 100}).status_code == 422
    assert client.post(f"{url}/visual-records", headers=a, json={**payload, "forward_samples": 19}).status_code == 422
    result = client.post(f"{url}/visual-records", headers=a, json=payload)
    assert result.status_code == 201, result.text
    assert result.json()["visual_signal_index"] == 72
    assert result.json()["visual_attention_score"] is None
    assert client.post(f"{url}/visual-records", headers=a, json=payload).status_code == 429
    assert len(client.get(f"{url}/visual-records", headers=a).json()) == 1
    assert client.get(f"{url}/visual-records", headers=b).status_code == 404
    from app.main import get_db
    db = client.app.dependency_overrides[get_db]()
    doc = db.visual_records.find_one({"session_id": sid})
    assert timedelta(days=89) < doc["expires_at"] - doc["captured_at"] <= timedelta(days=90)
    assert client.delete(f"{url}/visual-records", headers=b).status_code == 404
    assert client.delete(f"{url}/visual-records", headers=a).json()["deleted_count"] == 1
    assert client.delete(f"{url}/visual-consent", headers=a).json()["active"] is False
    assert client.post(f"{url}/visual-records", headers=a, json=payload).status_code == 409


def test_visual_consent_lease_expires(client):
    from datetime import datetime, timezone
    from app.main import get_db
    a = register(client, "lease@example.com")
    sid = client.post("/api/sessions", headers=a, json={"subject": "Chemistry"}).json()["id"]
    url = f"/api/sessions/{sid}"
    client.post(f"{url}/visual-consent", headers=a)
    db = client.app.dependency_overrides[get_db]()
    db.sessions.update_one({"user_id": client.get("/api/profile", headers=a).json()["id"]},
                           {"$set": {"visual_consent_expires_at": datetime(2000, 1, 1, tzinfo=timezone.utc)}})
    payload = {"algorithm_version": "face-presence-head-orientation-v1", "total_samples": 20,
               "valid_samples": 20, "face_samples": 18, "forward_samples": 12}
    assert client.post(f"{url}/visual-records", headers=a, json=payload).status_code == 409
    assert client.post(f"{url}/visual-consent", headers=a).status_code == 200
    assert client.post(f"{url}/status/pause", headers=a).status_code == 200
    assert client.post(f"{url}/visual-records", headers=a, json=payload).status_code == 409
