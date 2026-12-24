import os
import re
import time
import sqlite3
import secrets
import string
import imaplib
import smtplib
import email
from datetime import datetime, timedelta
from email.header import decode_header
from email.message import EmailMessage
import requests
import winrm
from dotenv import load_dotenv
from swarmchat.client import Client

load_dotenv()

# --- YAPILANDIRMA ---
SWARM_URL = os.getenv("SWARM_URL")
KANAL = os.getenv("SWARM_CHANNEL", "#helpdesk")

client_agent = Client(SWARM_URL, os.getenv("TOKEN_CLIENT"))
triyaj_agent = Client(SWARM_URL, os.getenv("TOKEN_TRIYJ"))
erisim_agent = Client(SWARM_URL, os.getenv("TOKEN_ERISIM"))
donanim_agent = Client(SWARM_URL, os.getenv("TOKEN_DONANIM"))
rapor_agent = Client(SWARM_URL, os.getenv("TOKEN_RAPOR"))

OLLAMA_MAIN_URL = os.getenv("OLLAMA_MAIN_URL")
MODEL_MAIN = os.getenv("MODEL_MAIN")
OLLAMA_HERMES_URL = os.getenv("OLLAMA_HERMES_URL")
MODEL_HERMES = os.getenv("MODEL_HERMES")

DC_IP = os.getenv("DC_IP")
DC_USER = os.getenv("DC_USER")
DC_PASS = os.getenv("DC_PASS")

GMAIL_USER = os.getenv("GMAIL_USER")
GMAIL_APP_PASS = os.getenv("GMAIL_APP_PASS")
ALLOWED_DOMAIN = os.getenv("ALLOWED_DOMAIN", "").strip().lower()
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip().lower()

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpdesk.db")
KORUMALI_HESAPLAR = {"administrator", "admin", "krbtgt", "guest", "root"}

# --- VERİTABANI (SQLite) ---
def db_baslat():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tarih TEXT NOT NULL,
                gonderen TEXT NOT NULL,
                konu TEXT NOT NULL,
                kategori TEXT NOT NULL,
                aksiyon TEXT NOT NULL,
                durum TEXT NOT NULL,
                sure_sn REAL NOT NULL
            )
        """)

def ticket_kaydet(gonderen, konu, kategori, aksiyon, durum, sure_sn):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO tickets (tarih, gonderen, konu, kategori, aksiyon, durum, sure_sn) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), gonderen, konu, kategori, aksiyon, durum, round(sure_sn, 2))
        )

def rapor_verisi_cek(gun_sayisi=30):
    baslangic = (datetime.now() - timedelta(days=gun_sayisi)).isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        toplam = cur.execute("SELECT COUNT(*) FROM tickets WHERE tarih >= ?", (baslangic,)).fetchone()[0]
        if toplam == 0:
            return None

        ort_sure = cur.execute("SELECT AVG(sure_sn) FROM tickets WHERE tarih >= ?", (baslangic,)).fetchone()[0] or 0
        kategoriler = cur.execute(
            "SELECT kategori, COUNT(*) FROM tickets WHERE tarih >= ? GROUP BY kategori", (baslangic,)
        ).fetchall()
        aksiyonlar = cur.execute(
            "SELECT aksiyon, COUNT(*) FROM tickets WHERE tarih >= ? GROUP BY aksiyon", (baslangic,)
        ).fetchall()
        durumlar = cur.execute(
            "SELECT durum, COUNT(*) FROM tickets WHERE tarih >= ? GROUP BY durum", (baslangic,)
        ).fetchall()

    return (
        f"Dönem: Son {gun_sayisi} Gün\n"
        f"Toplam Talep: {toplam}\n"
        f"Ortalama Çözüm Süresi: {ort_sure:.1f} saniye\n"
        f"Kategori Dağılımı: {dict(kategoriler)}\n"
        f"AD Aksiyon Dağılımı: {dict(aksiyonlar)}\n"
        f"İşlem Sonuçları: {dict(durumlar)}"
    )

# --- YARDIMCI FONKSİYONLAR ---
def ollama_sor(url, model, sistem_rolu, mesaj, max_token=400):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": sistem_rolu},
            {"role": "user", "content": mesaj}
        ],
        "stream": False,
        "options": {"num_predict": max_token}
    }
    resp = requests.post(url, json=payload, timeout=None)
    resp.raise_for_status()
    return resp.json()["message"]["content"].strip()

def gecici_parola_uret(uzunluk=10):
    """AD karmaşıklık politikasına uygun kriptografik geçici parola üretir."""
    havuz = string.ascii_letters + string.digits + "!@#$%"
    parola = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice("!@#$%")
    ]
    parola += [secrets.choice(havuz) for _ in range(uzunluk - 4)]
    secrets.SystemRandom().shuffle(parola)
    return "".join(parola)

def ad_guvenli_islem(aksiyon, kullanici_adi, gonderen_mail):
    if not re.match(r"^[a-zA-Z0-9._-]+$", kullanici_adi):
        return f"REDDEDİLDİ: Geçersiz kullanıcı adı formatı ({kullanici_adi}).", None, "REDDEDILDI"

    if not re.match(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$", gonderen_mail):
        return f"REDDEDİLDİ: Geçersiz e-posta formatı ({gonderen_mail}).", None, "REDDEDILDI"

    if kullanici_adi.lower() in KORUMALI_HESAPLAR:
        return "REDDEDİLDİ: Ayrıcalıklı (Admin/Sistem) hesaplar üzerinde otomasyon işlemi yapılamaz.", None, "REDDEDILDI"

    session = winrm.Session(DC_IP, auth=(DC_USER, DC_PASS), transport="ntlm")
    prefix = "$ProgressPreference = 'SilentlyContinue'; Import-Module ActiveDirectory; "
    strict_check = os.getenv("STRICT_EMAIL_CHECK", "true").lower() == "true"

    guvenlik_kontrolu = (
        f"$u = Get-ADUser -Identity '{kullanici_adi}' -Properties LockedOut, PasswordExpired, AdminCount, EmailAddress -ErrorAction Stop; "
        f"if ($u.AdminCount -eq 1) {{ Write-Output 'REDDEDILDI: Korumali yonetici (Tier-0) hesabi.'; exit 0 }}; "
    )

    if strict_check:
        guvenlik_kontrolu += (
            f"if ($u.EmailAddress -ne '{gonderen_mail}' -and $u.UserPrincipalName -ne '{gonderen_mail}') "
            f"{{ Write-Output 'REDDEDILDI: Talep gonderen e-posta ile hedef AD hesabi eslesmiyor.'; exit 0 }}; "
        )

    yeni_sifre = None

    if aksiyon == "UNLOCK_USER":
        ps_cmd = (
            f"{prefix}{guvenlik_kontrolu}"
            f"if ($u.LockedOut) {{ Unlock-ADAccount -Identity '{kullanici_adi}'; Write-Output 'BASARILI: {kullanici_adi} hesabinin kilidi acildi.' }} "
            f"else {{ Write-Output 'BILGI: {kullanici_adi} hesabi zaten kilitli degil (Enabled: ' + $u.Enabled + ').' }}"
        )
    elif aksiyon == "CHECK_USER":
        ps_cmd = (
            f"{prefix}{guvenlik_kontrolu}"
            f"$u | Select-Object SamAccountName, Enabled, LockedOut, PasswordExpired | Format-List | Out-String"
        )
    elif aksiyon == "RESET_PASSWORD":
        yeni_sifre = gecici_parola_uret(10)
        ps_cmd = (
            f"{prefix}{guvenlik_kontrolu}"
            f"$secPass = ConvertTo-SecureString '{yeni_sifre}' -AsPlainText -Force; "
            f"Set-ADAccountPassword -Identity '{kullanici_adi}' -Reset -NewPassword $secPass; "
            f"Set-ADUser -Identity '{kullanici_adi}' -ChangePasswordAtLogon $true; "
            f"Write-Output 'BASARILI: {kullanici_adi} parolasi sifirlandi. Ilk giriste degistirilmesi zorunlu kilindi.'"
        )
    else:
        return "BILGI: Otomatik AD aksiyonu gerekmiyor.", None, "BILGI"

    sonuc = session.run_ps(ps_cmd)
    if sonuc.status_code == 0:
        cikti = sonuc.std_out.decode("utf-8", errors="ignore").strip()
        if "REDDEDILDI:" in cikti:
            return cikti, None, "REDDEDILDI"
        if aksiyon == "RESET_PASSWORD" and "BASARILI:" in cikti:
            return cikti, yeni_sifre, "BASARILI"
        return cikti, None, "BASARILI"
    return f"AD HATASI: {sonuc.std_err.decode('utf-8', errors='ignore').strip()[:300]}", None, "HATA"

def eposta_gonder(alici, konu, icerik):
    msg = EmailMessage()
    msg["Subject"] = f"Re: {konu}"
    msg["From"] = GMAIL_USER
    msg["To"] = alici
    msg.set_content(icerik)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(GMAIL_USER, GMAIL_APP_PASS)
        smtp.send_message(msg)

def okunmamis_mailleri_getir():
    sonuclar = []
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    mail.login(GMAIL_USER, GMAIL_APP_PASS)
    mail.select("inbox")

    bulunan_idler = set()
    for arama in ('(UNSEEN SUBJECT "TICKET")', '(UNSEEN SUBJECT "RAPOR")'):
        status, mesajlar = mail.search(None, arama)
        if status == "OK" and mesajlar and mesajlar[0]:
            bulunan_idler.update(mesajlar[0].split())

    for num in sorted(bulunan_idler, key=int):
        _, data = mail.fetch(num, "(RFC822)")
        raw_msg = email.message_from_bytes(data[0][1])

        konu_parca, enc = decode_header(raw_msg["Subject"])[0]
        konu = konu_parca.decode(enc or "utf-8") if isinstance(konu_parca, bytes) else konu_parca
        gonderen = email.utils.parseaddr(raw_msg["From"])[1]

        govde = ""
        if raw_msg.is_multipart():
            for part in raw_msg.walk():
                if part.get_content_type() == "text/plain" and not part.get("Content-Disposition"):
                    govde = part.get_payload(decode=True).decode("utf-8", errors="ignore")
                    break
        else:
            govde = raw_msg.get_payload(decode=True).decode("utf-8", errors="ignore")

        sonuclar.append({"gonderen": gonderen, "konu": konu, "govde": govde.strip()})
    mail.logout()
    return sonuclar

# --- SİSTEM ROLLERİ ---
ROL_TRIYJ = (
    "Sen IT Helpdesk Koordinatörüsün. Gelen talebi analiz et. "
    "Parola, hesap kilidi, Active Directory veya erişim ile ilgiliyse SADECE 'ERISIM' yaz. "
    "Bilgisayar, yazıcı, ağ veya donanım ile ilgiliyse SADECE 'DONANIM' yaz."
)

ROL_ERISIM_HERMES = (
    "Sen Active Directory Erişim Uzmanısın. Gelen talepte geçen kullanıcı adını (örneğin agent1, agent2) bul. "
    "Eğer hesap kilidi açılması isteniyorsa ilk satıra SADECE şu formatı yaz: ACTION: UNLOCK_USER | USER: <kullanici_adi>\n"
    "Eğer parola sıfırlama isteniyorsa ilk satıra SADECE: ACTION: RESET_PASSWORD | USER: <kullanici_adi>\n"
    "Eğer hesap durumu soruluyorsa ilk satıra SADECE: ACTION: CHECK_USER | USER: <kullanici_adi>\n"
    "Kullanıcı adı yoksa veya farklı bir erişim talebiyse ilk satıra: ACTION: NONE | USER: none\n"
    "İkinci satırdan itibaren kısa Türkçe teknik notunu yaz."
)

ROL_DONANIM = (
    "Sen IT Donanım ve Sistem Destek Uzmanısın. Gelen arıza talebi için "
    "kısa, net ve adım adım Türkçe çözüm önerisi yaz."
)

ROL_KAPANIS = (
    "Sen IT Helpdesk Koordinatörüsün. Yalnızca sana verilen Gerçekleşen İşlem Sonucuna göre "
    "son kullanıcıya kibar, net ve kısa bir Türkçe e-posta yanıtı yaz. "
    "Yanıtın içine kesinlikle parola veya [Gönderilen Parola] gibi yer tutucular ekleme. "
    "İmza olarak sadece 'IT Destek Ekibi' yaz."
)

ROL_RAPOR = (
    "Sen IT Operasyonları ve Raporlama Uzmanısın. Sana verilen sayısal Helpdesk istatistiklerini "
    "IT Yöneticisi için net, maddeli ve aksiyon önerisi içeren kısa bir Türkçe Yönetici Özetine dönüştür. "
    "Sayıları kesinlikle değiştirme veya uydurma."
)

# --- ANA DÖNGÜ ---
db_baslat()
print("🤖 Autonomous IT Helpdesk Swarm v2.1 başlatıldı! 'TICKET' ve 'RAPOR' mailleri dinleniyor...")

while True:
    try:
        yeni_mailler = okunmamis_mailleri_getir()
        for t in yeni_mailler:
            konu_buyuk = t["konu"].upper()

            # --- RAPOR TALEBİ İŞLEME ---
            if "RAPOR" in konu_buyuk:
                if ADMIN_EMAIL and t["gonderen"].lower() != ADMIN_EMAIL:
                    print(f"🚫 Yetkisiz rapor talebi reddedildi: {t['gonderen']}")
                    continue

                gun = 365 if ("YILLIK" in konu_buyuk or "YIL" in konu_buyuk) else 30
                print(f"\n📊 Rapor talebi alındı ({t['gonderen']}): Son {gun} gün")
                ham_veri = rapor_verisi_cek(gun)

                if not ham_veri:
                    rapor_metni = f"Son {gun} gün içinde veritabanında kayıtlı destek talebi bulunamadı."
                else:
                    rapor_metni = ollama_sor(OLLAMA_MAIN_URL, MODEL_MAIN, ROL_RAPOR, ham_veri, max_token=500)

                eposta_gonder(t["gonderen"], t["konu"], f"{rapor_metni}\n\n---\nHam İstatistikler:\n{ham_veri or 'Veri yok'}")
                try:
                    rapor_agent.send(chat=KANAL, text=f"📊 **IT HELPDESK YÖNETİCİ RAPORU (Son {gun} Gün):**\n{rapor_metni}")
                except Exception as swarm_err:
                    print(f"⚠️ Rapor SwarmChat'e yazılamadı (mail gönderildi): {swarm_err}")

                print(f"✅ Rapor {t['gonderen']} adresine gönderildi.")
                continue

            # --- TICKET İŞLEME ---
            if ALLOWED_DOMAIN and not t["gonderen"].lower().endswith(f"@{ALLOWED_DOMAIN}"):
                print(f"🚫 Yetkisiz domain reddedildi: {t['gonderen']}")
                continue

            baslangic_zamani = time.time()
            tam_metin = f"Konu: {t['konu']}\nTalep: {t['govde']}"
            print(f"\n📩 Yeni Ticket alındı ({t['gonderen']}): {t['konu']}")

            client_agent.send(chat=KANAL, text=f"📩 **YENİ TALEBİM VAR ({t['gonderen']}):**\n{tam_metin}")

            kategori_ham = ollama_sor(OLLAMA_MAIN_URL, MODEL_MAIN, ROL_TRIYJ, tam_metin, max_token=20).upper()
            kategori = "ERISIM" if "ERISIM" in kategori_ham else "DONANIM"
            gecici_parola = None
            aksiyon_adi = "NONE"
            islem_durumu = "BASARILI"
            ad_sonuc = ""

            if kategori == "ERISIM":
                triyaj_agent.send(chat=KANAL, text="➡️ Talep `@erisim` (Hermes 3 + Active Directory) uzmanına atandı.")
                hermes_yanit = ollama_sor(OLLAMA_HERMES_URL, MODEL_HERMES, ROL_ERISIM_HERMES, tam_metin)

                eslesme = re.search(r"ACTION:\s*(UNLOCK_USER|CHECK_USER|RESET_PASSWORD)\s*\|\s*USER:\s*([a-zA-Z0-9._-]+)", hermes_yanit)
                if eslesme:
                    aksiyon_adi, hedef_user = eslesme.group(1), eslesme.group(2)
                    print(f"⚙️ DC üzerinde güvenli işlem çalıştırılıyor: {aksiyon_adi} -> {hedef_user}")
                    ad_sonuc, gecici_parola, islem_durumu = ad_guvenli_islem(aksiyon_adi, hedef_user, t["gonderen"])

                uzman_ozet = f"🔐 **Erişim Uzmanı (Hermes 3):**\n{hermes_yanit}\n\n🖥️ **DC İşlem Sonucu:**\n{ad_sonuc or 'Aksiyon tetiklenmedi.'}"
                erisim_agent.send(chat=KANAL, text=uzman_ozet)
            else:
                triyaj_agent.send(chat=KANAL, text="➡️ Talep `@donanim` uzmanına atandı.")
                donanim_yanit = ollama_sor(OLLAMA_MAIN_URL, MODEL_MAIN, ROL_DONANIM, tam_metin)
                uzman_ozet = f"🔧 **Donanım Uzmanı:**\n{donanim_yanit}"
                donanim_agent.send(chat=KANAL, text=uzman_ozet)

            # Güvenlik reddi veya hata durumunda LLM halüsinasyonunu engellemek için deterministik şablon kullan
            if islem_durumu in ("REDDEDILDI", "HATA"):
                kapanis_maili = (
                    "Merhaba,\n\n"
                    "Güvenlik politikaları veya sistem kısıtları nedeniyle talebiniz otomatik olarak gerçekleştirilemedi.\n\n"
                    f"Neden: {ad_sonuc}\n\n"
                    "Gerekli doğrulamalar için lütfen IT ekibiyle doğrudan iletişime geçin.\n\n"
                    "Saygılarımla,\nIT Destek Ekibi"
                )
            else:
                kapanis_girdisi = ad_sonuc if (kategori == "ERISIM" and ad_sonuc) else uzman_ozet
                kapanis_maili = ollama_sor(
                    OLLAMA_MAIN_URL, MODEL_MAIN, ROL_KAPANIS,
                    f"Talep:\n{tam_metin}\n\nGerçekleşen İşlem Sonucu:\n{kapanis_girdisi}"
                )

            triyaj_agent.send(chat=KANAL, text=f"✅ **Kullanıcıya Gönderilen Kapanış Maili:**\n{kapanis_maili}")

            mail_govdesi = kapanis_maili
            if gecici_parola:
                mail_govdesi += (
                    f"\n\n---\nGeçici Parolanız: {gecici_parola}\n"
                    "(Güvenliğiniz için ilk oturum açışınızda parolanızı değiştirmeniz istenecektir.)"
                )

            eposta_gonder(t["gonderen"], t["konu"], mail_govdesi)
            sure = time.time() - baslangic_zamani
            ticket_kaydet(t["gonderen"], t["konu"], kategori, aksiyon_adi, islem_durumu, sure)
            print(f"✅ Ticket çözüldü ({sure:.1f} sn) ve SQLite veritabanına kaydedildi.")

    except Exception as e:
        print(f"⚠️ Döngü hatası: {e}")

    time.sleep(20)
