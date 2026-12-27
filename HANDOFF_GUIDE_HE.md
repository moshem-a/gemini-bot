# מדריך הצגה ו-Handoff ללקוח — AgentOps Automations

מדריך קצר ומעשי עבורך (משה) לפגישת ההמשך עם הלקוח. המטרה: להראות תוך **20 דקות** ריפו עובד, מאובטח ושקוף עלויות שמחליף את משימות האוטומציה הפנימיות של Grokbot — בלי להפריע למפתחים לעבוד ב-Claude Code.

---

## שורת הפתיחה שלך (60 שניות)

> "אנחנו **לא נוגעים ב-Claude Code**. המפתחים שלכם נשארים עם הכלי שהם אוהבים ל-IDE. מה שבנינו כאן מחליף אך ורק את ה-Grokbot והאוטומציות הפנימיות החוזרות — סקירות PR אוטומטיות, טיוטות ארכיטקטורה, ותפעול סקרייפרים — באמצעות Google ADK 2.0, סנאפשוטים ב-Cloud Run (בלי לנהל VMs), ופלאגין מוכן ל-Antigravity. כל דבר כאן נשלט בקובץ YAML, נעצר לפני PR או Deploy לאישור אנושי, ומראה בזמן אמת כמה עלתה כל ריצה — כולל איך מגיעים לחיסכון של 50–90%."

---

## מהלך פגישה (20 דקות)

| דקות | שלב | מה אתה עושה בפועל |
| :--- | :--- | :--- |
| **0–2** | מסגור ומיקוד | אומר את שורת הפתיחה ("לא נוגעים ב-Claude Code") ומחדד את 3 הדרישות שלהם: חיסכון משמעותי בעלות הטוקנים, פשטות הפעלה ("קל") בלי לנהל VMs, וגמישות להחליף מודלים לפי טירים. |
| **2–10** | דמו חי (4 פקודות) | מריץ את הפקודות למטה בטרמינל במצב `--demo` (אפס תלות ב-credentials או ברשת) ומראה תוצאה, HITL gate, ועלות לריצה. |
| **10–13** | "תראו כמה קל להרחיב" | פותח 3 קבצים קצרים בלבד: `config/models.yaml` (החלפת מודל בשורה), `bots/daily-digest.yaml` (בוט ללא קוד), `environments/dev-scraper.yaml` (סנאפשוט + הרשאות). |
| **13–17** | השוואה וטיפול בהתנגדויות | עובר על טבלת **Grokbot היום מול AgentOps** ועונה ישירות לשאלות על VMs, ה-Ops, עומסים גבוהים, ו-`gemini-helium`. |
| **17–20** | סגירה ו-CTA | מסכם PoC ממוקד של **שבוע אחד** על workflow אמיתי אחד עם מדידת איכות ועלות לריצה מול הבנצ'מרק שלהם. |

---

## פקודות דמו להעתקה והדבקה

הרץ מהשורש של הריפו (לא נדרש חיבור ענן במצב `--demo`; אם ה-venv כבר מופעל אפשר לקצר ל-`agentops ...`):

```bash
# 1. PR Review Loop — לולאה תחומה (reviewer על gemini-4-neon, developer על gemini-4-hydrogen)
.venv/bin/python -m agentops.cli run pr-review --demo

# 2. Scraping Fleet — עוצר אוטומטית ב-HITL gate (awaiting_approval) לפני PR/Deploy!
.venv/bin/python -m agentops.cli run scraping-fleet --demo

# 3. Scraping Fleet — אישור אנושי מפורש לאחר בדיקת האבחנה:
.venv/bin/python -m agentops.cli run scraping-fleet --demo --approve

# 4. Architect — הפקת תכנית ארכיטקטורה ו-ADR על tier חזק (gemini-4-argon)
.venv/bin/python -m agentops.cli run architect \
  --component "ingestion-gateway" \
  --requirements "Rate-limited webhook ingestion writing to Pub/Sub" \
  --demo

# 5. דוח עלויות וחיסכון (במצב --demo הטוקנים סינתטיים להדגמת המנגנון; את החיסכון האמיתי מודדים ב-PoC על ריצות לייב)
.venv/bin/python -m agentops.cli cost-report --baseline-monthly-usd 20000
```

*בונוס של 10 שניות אם הם שואלים "איך מוודאים שהבוט לא חורג?"* — הרץ את חבילת ה-Evals שמאמתת את ה-HITL gate ומשווה עלויות בין המודלים:

```bash
.venv/bin/python evals/benchmark.py --demo --tiers fast,coder,architect
```

---

## השוואה כנה: Grokbot היום vs. AgentOps

| קריטריון | Grokbot היום | AgentOps (ADK 2.0 + Cloud Run + Antigravity Plugin) |
| :--- | :--- | :--- |
| **סביבות הרצה (Snapshots)** | סביבה אבסטרקטית ומנוהלת (בלי לנהל VMs ובלי עלות תשתית נפרדת — משלמים על טוקנים) | אותו קונספט אבסטרקטי דרך `environments/*.yaml` → Cloud Run (`--min-instances=0`, Scale-to-Zero), בלי לנהל VMs; עלות compute שולית לריצה |
| **תזמור Workflows** | חוויה שיחתית נוחה ומהירה מעל ריפו הגדרות ("חיילים") | ADK 2.0 Graph `Workflow` דטרמיניסטי עם תקרת איטרציות קשיחה (`1–5`) מעל אותו קונספט של ריפו הגדרות |
| **מודלים ועלות** | גבוהה מאוד בטוקנים בעומסים גדולים (מנוע מרכזי יקר) | Tiering שקוף ב-`config/models.yaml` (`gemini-4-hydrogen` / `gemini-4-neon` / `gemini-4-argon`) + Flex (50%) + Implicit Caching (95%) + SP (10%) |
| **אבטחה ו-Secrets** | מנוהל בתוך פלטפורמת צד ג' (פחות שליטה על גבול הרשת וה-IAM) | Vertex AI ADC (Zero-Key), קונטיינר `non-root`, Google Secret Manager, ו-HMAC ל-webhooks תחת חשבון ה-GCP שלכם |
| **בקרה (HITL)** | מנוהל לפי הגדרות הבוט | שער מובנה בקוד שעוצר אוטומטית לפני `open_pr`, `merge_pr`, `deploy_dev`, `deploy_prod` עד אישור מפורש |
| **שימוש ללא מתכנת** | חוויית יצירה מיידית ו"קלה" במיוחד | הוספת קובץ `bots/<name>.yaml` בדקות + הפעלה מ-`adk web` או מהפלאגין ב-Antigravity / Gemini Agent |
| **פער אמיתי (שקיפות מלאה)** | מוצר SaaS בשל שכבר מחובר ליום-יום הקיים שלכם | כרגע זה PoC שמחליף את הליבה; לפני פרודקשן מלא צריך Rate Limiter מבוזר (Redis/Cloud Armor), אימות IAM/IAP במקום Bearer token, וצמצום IAM פר-secret (מתועד ב-`TODO(security)`) |

---

## תשובות ישירות להתנגדויות קשות

1. **"אנחנו לא רוצים לנהל עוד VMs או שרתים."**
   אתה מדגיש שאין כאן VMs בכלל. כל סביבה מוגדרת ב-YAML (`environments/dev-python.yaml`, `dev-scraper.yaml`), נבנית ל-container snapshot דרך `agentops build-env` ו-`infra/deploy.sh`, ורצה על Cloud Run עם `--min-instances=0`. כשלא רצה אוטומציה — העלות התשתיתית היא אפס.

2. **"יש לנו אנשי Ops / Product שלא כותבים Python — איך הם משתמשים בזה?"**
   להוספת בוט חדש הם לא נוגעים ב-Python: משכפלים את `bots/daily-digest.yaml` (כ-10 שורות YAML) לפי הסקיל `create-automation`, ומריצים דרך `adk web .` או הפלאגין ב-Antigravity. גם הסודות וההרשאות נשארים בשליטת צוות ה-Platform בלבד.

3. **"מה עם מיליוני משימות stateless ביום — איך זה עומד מול Luna?"**
   תהיה הכי כן ומדויק: לעומסי **מיליוני משימות stateless** (חילוץ, סיווג, בדיקות סקרייפרים) הארכיטקטורה של Cloud Run + Vertex AI Flex מתאימה מצוין כי היא מתרחבת אוטומטית בלי ניהול VM ובלי תקורת state. לעומסים אינטראקטיביים או עם דרישות latency צפופות, משווים ראש-בראש מול Luna על מדגם אמיתי שלהם (עלות ל-1,000 משימות + p95 latency + איכות), ושומרים על החופש לנתב לפי קובץ הקונפיג.

4. **"שמענו על `gemini-helium` — הוא כבר בפנים?"**
   תענה בשקיפות: `gemini-helium` עדיין **לא מאונדקס בתיעוד הציבורי של Gemini API**, לכן לא הכנסנו אותו כברירת מחדל. היום ה-PoC רץ על מזהי **Gemini 4 GA מאומתים** (`gemini-4-hydrogen`, `gemini-4-neon`, `gemini-4-argon`, `gemini-4-carbon`, ו-`gemini-v4p1s-rev25-skimaki-cyber-permissive-raw-thoughts` לאבטחה). ברגע ש-`gemini-helium` ייפתח בפרויקט שלהם — מחליפים שורה אחת ב-`config/models.yaml` ומריצים `evals/benchmark.py` כדי למדוד אותו.

5. **"למה `adk web` / Gemini Agent במקום שנבנה לעצמנו UI פנימי?"**
   כי חבל לבזבז שבועות הנדסה על צ'אט, צפייה ב-traces, וניהול sessions. `adk web` נותן ממשק ניפוי והרצה מיידי מעל אותו `agentops/agent.py`, והפלאגין (`plugin/`) מנגיש את ה-skills והחוקים ישר בתוך Antigravity. ה-API ב-FastAPI (`agentops/server.py`) נשאר זמין אם תרצו לחבר בעתיד Slack, Jira או פורטל פנימי.

6. **"מאיפה מגיע המספר של 50–90% חיסכון? זו לא הגזמה?"**
   תסביר שזה **לא** קסם של מודל אחד, אלא שילוב מצטבר של 5 מנופים מדידים:
   - **Tiering:** לא שולחים משימות פשוטות למודל ארכיטקטורה — רוב השלבים יורדים ל-`gemini-4-hydrogen` (`$0.75`/`$3.75` ב-Flex) במקום `gemini-4-argon` (`$4.00`/`$20.00` ב-Standard).
   - **`thinking_level=low`:** חותך טוקני חשיבה (שמתומחרים כ-output) בשלבים שגרתיים.
   - **Flex Service Tier:** **50% הנחה** מיידית על משימות רקע שלא דורשות latency אינטראקטיבי.
   - **Implicit Caching:** **95% הנחה** על input tokens חוזרים (הוראות מערכת, קבצי קוד, פרומפטים קבועים — למשל `$0.0375` למיליון ב-`gemini-4-hydrogen` Flex).
   - **Vertex AI Committed Spend (SP):** עוד **10% הנחה** נוספת מעל המחיר המוזל.

---

## הקריאה לפעולה — PoC של שבוע אחד

סגור את הפגישה עם הצעה פשוטה ובלי סיכון:

1. **יום 1:** הלקוח בוחר **workflow אמיתי אחד** שרץ היום ב-Grokbot (למשל `scraping-fleet` על סקרייפר אחד, או `pr-review` על ריפו פנימי אחד) ומגדיר 10–20 מקרי בוחן.
2. **ימים 2–3:** מחברים לפרויקט GCP עם Vertex AI ADC (ללא מפתחות סטטיים), מגדירים סנאפשוט אחד ב-`environments/`, ומעלים ב-`evals/golden_trajectories.jsonl` את המקרים שלהם.
3. **ימים 4–5:** מריצים את `evals/benchmark.py` מול הבנצ'מרק של הלקוח ומציגים טבלה אחת ברורה: **איכות (Pass/Fail) + זמן ריצה + עלות אמיתית לריצה** מול Grokbot היום — ומחליטים לפי המספרים אם להרחיב.
