# גישה ל-WhatsApp CRM מבחוץ דרך Cloudflare

## למה Tunnel ולא Cloudflare Pages
הנתונים (מסד הנתונים של וואטסאפ) והשליחה (אפליקציית וואטסאפ) נמצאים רק על ה-Mac.
לכן לא מעלים את ה-CRM לענן. מחברים את השרת המקומי דרך **Cloudflare Tunnel**, ושמים לפניו **Cloudflare Access**,
כך שרק המייל שלך יכול להיכנס (קוד חד-פעמי למייל). ההודעות לא נשמרות אצל Cloudflare, הן רק עוברות דרכו.

השרת עצמו מסרב לכל בקשה שמגיעה דרך Cloudflare אם הכתובת אינה `CRM_TUNNEL_HOST` או בלי זהות Access שתואמת ל-`CRM_ALLOWED_EMAIL`,
כך ש-Quick Tunnel (`trycloudflare.com`) בלי Access לא יעבוד, וזה בכוונה.

**דרישות:** חשבון Cloudflare + דומיין שמנוהל ב-Cloudflare. ה-Mac צריך להיות דלוק, ווואטסאפ מחובר.

## הקמה (פעם אחת)
```bash
brew install cloudflared
cloudflared tunnel login                      # נפתח דפדפן, בוחרים את הדומיין
cloudflared tunnel create wa-crm
cloudflared tunnel route dns wa-crm crm.YOUR-DOMAIN.com
```

צור את `~/.cloudflared/config.yml`:
```yaml
tunnel: wa-crm
credentials-file: /Users/YOU/.cloudflared/<TUNNEL-ID>.json
ingress:
  - hostname: crm.YOUR-DOMAIN.com
    service: http://localhost:8765
    originRequest:
      access:
        required: true
        teamName: YOUR-TEAM
        audTag:
          - YOUR-APPLICATION-AUD
  - service: http_status:404
```

**חובה, לפני שמפעילים:** ב-Cloudflare Zero Trust:
Access → Applications → Add → Self-hosted → Domain: `crm.YOUR-DOMAIN.com`
→ Policy: Allow → Include → Emails → המייל שלך.

## הפעלה
```bash
python3 -m venv ~/.local/share/wa-crm-tunnel
source ~/.local/share/wa-crm-tunnel/bin/activate
python -m pip install 'PyJWT[crypto]>=2.10,<3'
export CRM_ACCESS_TEAM=YOUR-TEAM
export CRM_ACCESS_AUD=YOUR-APPLICATION-AUD
./tunnel.sh you@example.com crm.YOUR-DOMAIN.com
```
בפעם הראשונה פתח את הכתובת שהסקריפט מדפיס (עם `?k=…`). זה מפתח **חד-פעמי** שתקף **15 דקות**: השרת מחליף אותו בכניסה (עוגייה מאובטחת בדפדפן), ואחרי זה הוא כבר לא שווה כלום. משם מספיק `https://crm.YOUR-DOMAIN.com/`. לדפדפן נוסף, או אחרי שהכניסה פגה, מריצים שוב את `./tunnel.sh` ומקבלים קישור חדש.

## אבטחה
- בלי Access אין גישה (השרת מחזיר 403).
- **ארבעה אישורים נפרדים**, כך שדליפה של אחד לא פותחת את האחרים (פירוט ב-`crm_auth.py`):
  - **מפתח כניסה** (`?k=…`): חד-פעמי וקצר-מועד. רק הגיבוב (hash) שלו נשמר, ב-`data/.bootstrap/`. קישור שנשאר בהיסטוריה של הדפדפן או בלוג כבר לא עובד.
  - **כניסת דפדפן**: מזהה אקראי בעוגייה `HttpOnly; SameSite=Strict`, ודרך ה-Tunnel גם `Secure`. נשמר כגיבוב ב-`data/.sessions.json` ופג מעצמו. בעמוד "חיבורים" › "פרטיות ו-AI" אפשר לנתק את כל הדפדפנים האחרים.
  - **טוקן API**: נגזר מהכניסה הספציפית, ונדרש **ביחד** עם העוגייה. בקשה מאתר אחר (Origin זר) נחסמת.
  - **טוקן הגשר** (`data/.bridge-token`): רק בין השרת לשירות המכשיר המקושר, על `127.0.0.1`. הוא לא נשלח לדפדפן ולא עובר ב-Tunnel.
- **אל תחשוף דרך ה-Tunnel את פורט 8766** (שירות המכשיר המקושר). רק `http://localhost:8765` ב-`ingress`.
- הקובץ הישן `data/.token` (טוקן אחד לכל דבר) כבר לא בשימוש: השרת מוחק אותו בעלייה. אחרי העדכון צריך להפעיל מחדש גם את שירות המכשיר המקושר (`launchctl kickstart -k gui/$(id -u)/com.whatsapp-crm.bridge`) כדי שיעבור לטוקן הגשר החדש.
- שליחת הודעה דורשת אישור מפורש בחלון האישור.

השרת בודק את חתימת ה־JWT של Access באמצעות המפתח הציבורי של הארגון, וכן את המנפיק, מזהה האפליקציה, המייל והתפוגה. שם הצוות הוא החלק שלפני `.cloudflareaccess.com`. את ה־AUD מוצאים בהגדרות אפליקציית Access. [תיעוד Cloudflare](https://developers.cloudflare.com/tunnel/reference/origin-parameters/)
