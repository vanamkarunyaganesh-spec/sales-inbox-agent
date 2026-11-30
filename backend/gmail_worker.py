"""Private worker. Never run against the public demo database."""
import os, time, sqlite3, base64, re
from email.message import EmailMessage
from email.utils import parseaddr
import requests

def token():
    r=requests.post("https://oauth2.googleapis.com/token",data=dict(client_id=os.environ["GMAIL_CLIENT_ID"],client_secret=os.environ["GMAIL_CLIENT_SECRET"],refresh_token=os.environ["GMAIL_REFRESH_TOKEN"],grant_type="refresh_token"),timeout=20)
    r.raise_for_status()
    return r.json()["access_token"]

def api(access, method, path, **kwargs):
    r=requests.request(method,"https://gmail.googleapis.com/gmail/v1/users/me/"+path,headers={"Authorization":"Bearer "+access},timeout=25,**kwargs)
    r.raise_for_status()
    return r.json()

def body(part):
    if part.get("mimeType")=="text/plain":
        data=part.get("body",{}).get("data","")
        return base64.urlsafe_b64decode(data+"="*(-len(data)%4)).decode("utf-8","replace")
    return "\n".join(body(p) for p in part.get("parts",[]))

def eligible(headers, text, own):
    sender=parseaddr(headers.get("from",""))[1].lower()
    if not sender or sender==own or any(x in sender for x in ("noreply","no-reply","mailer-daemon","postmaster")): return False
    if any(headers.get(k) for k in ("list-id","list-unsubscribe","auto-submitted","precedence")): return False
    if headers.get("reply-to") and parseaddr(headers["reply-to"])[1].lower()!=sender: return False
    if re.search(r"payment|invoice|refund|discount|complaint|urgent|password|otp|bank|contract|tender|unsubscribe|interview|recruit|offer letter|job application",text,re.I): return False
    return bool(re.search(r"\b(product enquiry|product inquiry|request a demo|schedule a demo|interested in your product)\b",text,re.I))

def poll():
    from backend.main import Email, Batch, ingest
    access=token()
    own=api(access,"GET","profile")["emailAddress"].lower()
    label=os.environ.get("GMAIL_SALES_LABEL_ID","").strip()
    if not label: raise RuntimeError("Dedicated sales label required")
    records=api(access,"GET","messages",params={"labelIds":[label,"INBOX"],"q":"is:unread newer_than:1d","maxResults":20}).get("messages",[])
    with sqlite3.connect(os.environ.get("GMAIL_STATE_DB","gmail_state.db")) as c:
        c.execute("CREATE TABLE IF NOT EXISTS handled(id TEXT PRIMARY KEY, thread TEXT, state TEXT)")
        for item in records:
            mid=item["id"]
            if c.execute("SELECT 1 FROM handled WHERE id=?",(mid,)).fetchone(): continue
            m=api(access,"GET","messages/"+mid,params={"format":"full"})
            h={x["name"].lower():x["value"] for x in m["payload"].get("headers",[])}
            text=body(m["payload"])[:20000]
            subject=h.get("subject","")[:500]
            # Keep classification local: never transmit actual customer content to Gemini.
            if os.environ.get("GEMINI_API_KEY"): raise RuntimeError("Run private worker without GEMINI_API_KEY")
            ingest(Batch(emails=[Email(id="gmail-"+mid,thread_id="gmail-"+m["threadId"],subject=subject,body=text)]))
            sent_before=c.execute("SELECT 1 FROM handled WHERE thread=? AND state IN ('reserved','sent')",(m["threadId"],)).fetchone()
            send=os.environ.get("GMAIL_AUTO_SEND")=="1" and not sent_before and eligible(h,subject+" "+text,own) and bool(h.get("message-id"))
            c.execute("INSERT INTO handled VALUES(?,?,?)",(mid,m["threadId"],"reserved" if send else "review"))
            c.commit()
            if send:
                reply=EmailMessage()
                reply["To"]=parseaddr(h["from"])[1]
                reply["From"]=own
                reply["Subject"]=subject if subject.lower().startswith("re:") else "Re: "+subject
                reply["In-Reply-To"]=h["message-id"]
                reply["References"]=h["message-id"]
                reply["Auto-Submitted"]="auto-replied"
                reply.set_content("Thank you for your product enquiry. This is an automated acknowledgement. Your message has been received for review by the sales team.")
                raw=base64.urlsafe_b64encode(reply.as_bytes()).decode()
                api(access,"POST","messages/send",json={"raw":raw,"threadId":m["threadId"]})
                c.execute("UPDATE handled SET state='sent' WHERE id=?",(mid,))
                c.commit()

if __name__=="__main__":
    if not os.environ.get("DB_PATH"): raise SystemExit("Set DB_PATH to a private database, never the public demo")
    while True:
        try: poll()
        except Exception as exc: print("Gmail worker error:",type(exc).__name__,flush=True)
        time.sleep(60)
