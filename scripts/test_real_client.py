from app.config import Settings
from app.kipps.real_client import RealKippsClient
from app.models import Guest, Stage

c = RealKippsClient(Settings())
g = Guest(phone="919999900002", name="Priya Test", language="hinglish", guests=6)
saved = c.upsert_contact(g)
print("saved:", saved.contact_id, saved.status)
print("stage ->", c.update_stage("919999900002", Stage.QUOTED).status)