from app.kipps.live_contacts import KippsContacts

k = KippsContacts()
c = k.upsert("919999900001", "Rahul Test", {
    "checkin_date": "2027-01-05", "checkout_date": "2027-01-07",
    "guest_count": 4, "preferred_language": "English",
    "property_name": "Saffron Hills Villa", "stay_count": 0})
print("created/updated:", c.get("id"), c.get("custom_fields", {}).get("stage"))

c = k.update_stage("919999900001", "QUOTED")
print("stage now:", c.get("custom_fields", {}).get("stage"))