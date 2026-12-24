"""Live check with the real model and a fake Meta. Refuses to run outside TEST_MODE (set TEST_MODE=true for it). See README."""
import anthropic, dataclasses, hashlib, hmac, json, tempfile, time
from datetime import datetime, timedelta
from fastapi.testclient import TestClient
from app.config import Settings
from app.db import Database
from app.booking import BookingClient
from app.agent import Bot
from app.worker import Worker
from app.outbox import Outbox
from app.web import create_app
s=dataclasses.replace(Settings(),wa_token="x",wa_phone_number_id="111",wa_app_secret="sec",wa_verify_token="v",media_dir=tempfile.mkdtemp())
assert s.test_mode
db=Database(s.database_url); G="380440000301"


def make_pdf(lines):
    text="BT /F1 14 Tf 72 760 Td 22 TL "+" ".join(f"({l}) Tj T*" for l in lines)+" ET"
    objs=["<</Type/Catalog/Pages 2 0 R>>","<</Type/Pages/Kids[3 0 R]/Count 1>>",
          "<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
          f"<</Length {len(text)}>>stream\n{text}\nendstream","<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out,offsets="%PDF-1.4\n",[]
    for i,o in enumerate(objs,1):
        offsets.append(len(out)); out+=f"{i} 0 obj{o}endobj\n"
    start=len(out)
    out+=f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n"+"".join(f"{o:010d} 00000 n \n" for o in offsets)
    return (out+f"trailer<</Size {len(objs)+1}/Root 1 0 R>>\nstartxref\n{start}\n%%EOF").encode()


PDF=make_pdf(["Demo Bank - payment receipt - TEST","Amount: 2100.00 UAH","Date: 24.12.2026 09:15","Status: completed"])
class W:
    def send(self,to,m):
        k=m["type"]
        print("  ->",to.get("to"),k,(m[k].get("body") or m[k].get("link") or json.dumps(m[k],ensure_ascii=False))[:900]); return f"w{time.time_ns()}"
    def upload(self,p): print("  [upload]",p[-4:]); return "M"
    def download(self,i): return PDF
bot=Bot(s,db,BookingClient(s.booking_url,s.booking_key),anthropic.Anthropic(api_key=s.anthropic_api_key,timeout=30,max_retries=3))
w=W(); wk=Worker(db,bot,None,0,s.media_dir,w); ob=Outbox(db,w); c=TestClient(create_app(s,db,bot,wk,run_background=False,outbox=ob))
n=0
def say(type_="text",**x):
    global n; n+=1
    print(">>",x)
    b=json.dumps({"entry":[{"changes":[{"field":"messages","value":{"metadata":{"phone_number_id":"111"},"contacts":[{"wa_id":G,"profile":{"name":"Тест"}}],"messages":[{"id":f"e2e{time.time_ns()}","from":G,"type":type_,type_:x}]}}]}]}).encode()
    h={"X-Hub-Signature-256":"sha256="+hmac.new(b"sec",b,hashlib.sha256).hexdigest()}
    assert [c.post("/webhook",content=b,headers=h).status_code for _ in range(2)]==[200,200]
    wk.run_due(now=datetime.now().astimezone()+timedelta(seconds=1))
    while ob.flush(): pass
say(body="Добрий день, лісова хатинка на 10-11 січня на двох, і скиньте фото")
say(body="Так, № 2, бронюю")
say(body="Шевченко Тарас Григорович")
say("document",id="d",mime_type="application/pdf")
with db.conn() as k:
    print("reserves",k.execute("select count(*) n from reserves r join conversations v on v.id=r.conversation_id where v.phone=%s",("+"+G,)).fetchone())
    k.execute("delete from conversations where phone=%s",("+"+G,))
