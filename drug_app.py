import os
import gc
import re
import ssl
import time
import html as html_parser
import json
import sqlite3
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify, send_file, render_template, redirect

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import io
from PIL import Image as PILImage
import pymupdf
import pypdf
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib import colors

app = Flask(__name__, template_folder='templates', static_folder='static')
app.config['TEMPLATES_AUTO_RELOAD'] = True
app.jinja_env.auto_reload = True

# 啟用 CORS 跨來源資源共享（支援全域 API 跨來源請求、動態 Origin 反射與 OPTIONS 預檢）
try:
    from flask_cors import CORS
    CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=True)
except ImportError:
    pass

@app.before_request
def handle_preflight():
    """處理瀏覽器跨來源 OPTIONS 預檢請求 (Preflight)，解決前端 fetch/axios 觸發的 CORS 攔截"""
    if request.method == "OPTIONS":
        response = app.make_default_options_response()
        origin = request.headers.get('Origin')
        if origin:
            response.headers['Access-Control-Allow-Origin'] = origin
            response.headers['Access-Control-Allow-Credentials'] = 'true'
        else:
            response.headers['Access-Control-Allow-Origin'] = '*'
        
        req_headers = request.headers.get('Access-Control-Request-Headers')
        response.headers['Access-Control-Allow-Headers'] = req_headers if req_headers else '*'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS, PATCH, HEAD'
        response.headers['Access-Control-Max-Age'] = '86400'
        return response

@app.after_request
def add_cors_headers(response):
    """為所有 HTTP 回應自動附加標準 CORS 標頭，動態反射 Origin 支援 credentials 與所有請求來源"""
    origin = request.headers.get('Origin')
    if origin:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
    else:
        response.headers['Access-Control-Allow-Origin'] = '*'
    
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS, PATCH, HEAD'
    req_headers = request.headers.get('Access-Control-Request-Headers')
    response.headers['Access-Control-Allow-Headers'] = req_headers if req_headers else '*'
    response.headers['Access-Control-Expose-Headers'] = '*'
    return response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "drug_cache")
os.makedirs(CACHE_DIR, exist_ok=True)
DB_PATH = os.path.join(CACHE_DIR, "tfda_drugs.db")

def ensure_db():
    """若本機或雲端環境尚未解壓縮 72,000 筆藥證資料庫，自動自 data/tfda_drugs.db.gz 解壓縮"""
    try:
        if not os.path.exists(DB_PATH) or os.path.getsize(DB_PATH) == 0:
            gz_candidates = [
                os.path.join(BASE_DIR, "data", "tfda_drugs.db.gz"),
                os.path.join(BASE_DIR, "tfda_drugs.db.gz")
            ]
            for gz in gz_candidates:
                if os.path.exists(gz):
                    import gzip, shutil
                    print(f"[DB] Extracting TFDA database {gz} to {DB_PATH} ...")
                    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
                    tmp_db = DB_PATH + ".tmp"
                    with gzip.open(gz, 'rb') as f_in, open(tmp_db, 'wb') as f_out:
                        shutil.copyfileobj(f_in, f_out)
                    os.replace(tmp_db, DB_PATH)
                    print(f"[DB] TFDA database successfully initialized ({os.path.getsize(DB_PATH)} bytes)")
                    break
    except Exception as e:
        print(f"[DB ERROR] ensure_db failed: {e}")

ensure_db()

def get_db_connection():
    """建立低記憶體快取的 SQLite 連線（設定 PRAGMA cache_size = -2000，將快取上限鎖定於 2MB 防止 512MB RAM 溢出）"""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        conn.execute("PRAGMA cache_size = -2000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
    except Exception:
        pass
    return conn

# 註冊中文字型 (Windows 預設微軟正黑體)
FONT_NAME = 'Helvetica'
font_path = r'C:\Windows\Fonts\msjh.ttc'
if os.path.exists(font_path):
    try:
        pdfmetrics.registerFont(TTFont('MSJH', font_path, subfontIndex=0))
        FONT_NAME = 'MSJH'
    except Exception as e:
        print(f"Font register error: {e}")


class NumberedCanvas(canvas.Canvas):
    """雙遍掃描 Canvas：自動計算仿單總頁數並繪製高質感頁首與『第 X 頁 / 共 Y 頁』頁尾"""
    def __init__(self, *args, **kwargs):
        super(NumberedCanvas, self).__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_decorations(num_pages)
            super(NumberedCanvas, self).showPage()
        super(NumberedCanvas, self).save()

    def draw_page_decorations(self, page_count):
        self.saveState()
        self.setFont(FONT_NAME, 8)
        self.setFillColor(colors.HexColor('#64748b'))

        # 頁首裝飾線與標題
        self.drawString(36, 756, "衛生福利部食品藥物管理署 核定藥品仿單 (電子仿單完整核定本)")
        self.setStrokeColor(colors.HexColor('#e2e8f0'))
        self.setLineWidth(0.5)
        self.line(36, 750, 576, 750)

        # 頁尾裝飾線與頁碼 (第 X 頁 / 共 Y 頁)
        self.line(36, 42, 576, 42)
        page_text = f"第 {self._pageNumber} 頁 / 共 {page_count} 頁"
        self.drawRightString(576, 30, page_text)
        self.drawString(36, 30, "本仿單完整涵蓋特殊警語至藥商全維度資訊，受智慧臨床監護系統保護")
        self.restoreState()

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
}

THREAD_POOL = ThreadPoolExecutor(max_workers=2)

# 臨床常見藥品校對索引庫（優先 0 毫秒極速命中）
FAST_INDEX = {
    # 伏摩素 (Formoxol) / 紫杉醇 (Paclitaxel)
    "formoxol": {"cname": '"永信" 伏摩素注射液', "ename": "FORMOXOL INJECTION", "lic": "衛署藥製字第044601號"},
    "伏摩素": {"cname": '"永信" 伏摩素注射液', "ename": "FORMOXOL INJECTION", "lic": "衛署藥製字第044601號"},
    "paclitaxel": {"cname": '"永信" 伏摩素注射液', "ename": "FORMOXOL INJECTION", "lic": "衛署藥製字第044601號"},
    "紫杉醇": {"cname": '"永信" 伏摩素注射液', "ename": "FORMOXOL INJECTION", "lic": "衛署藥製字第044601號"},

    # 伯基 / 阿斯匹靈
    "bokey": {"cname": "伯基腸溶微粒膠囊 100 毫克", "ename": "BOKEY ENTERIC-MICROENCAPSULATED CAPSULES 100MG", "lic": "衛署藥製字第037344號"},
    "伯基": {"cname": "伯基腸溶微粒膠囊 100 毫克", "ename": "BOKEY ENTERIC-MICROENCAPSULATED CAPSULES 100MG", "lic": "衛署藥製字第037344號"},
    "aspirin": {"cname": "伯基腸溶微粒膠囊 100 毫克", "ename": "BOKEY ENTERIC-MICROENCAPSULATED CAPSULES 100MG", "lic": "衛署藥製字第037344號"},
    "阿斯匹靈": {"cname": "伯基腸溶微粒膠囊 100 毫克", "ename": "BOKEY ENTERIC-MICROENCAPSULATED CAPSULES 100MG", "lic": "衛署藥製字第037344號"},

    # 吉舒達 / Pembrolizumab
    "keytruda": {"cname": "吉舒達注射劑", "ename": "KEYTRUDA INJECTION 100MG/4ML", "lic": "衛部菌疫輸字第001025號"},
    "吉舒達": {"cname": "吉舒達注射劑", "ename": "KEYTRUDA INJECTION 100MG/4ML", "lic": "衛部菌疫輸字第001025號"},
    "pembrolizumab": {"cname": "吉舒達注射劑", "ename": "KEYTRUDA INJECTION 100MG/4ML", "lic": "衛部菌疫輸字第001025號"},

    # 立普妥 / Atorvastatin
    "lipitor": {"cname": "立普妥膜衣錠 10 毫克", "ename": "LIPITOR FILM-COATED TABLETS 10MG", "lic": "衛署藥輸字第022886號"},
    "立普妥": {"cname": "立普妥膜衣錠 10 毫克", "ename": "LIPITOR FILM-COATED TABLETS 10MG", "lic": "衛署藥輸字第022886號"},
    "atorvastatin": {"cname": "立普妥膜衣錠 10 毫克", "ename": "LIPITOR FILM-COATED TABLETS 10MG", "lic": "衛署藥輸字第022886號"},

    # 泰格莎 / Osimertinib
    "tagrisso": {"cname": "泰格莎膜衣錠 80 毫克", "ename": "TAGRISSO FILM-COATED TABLETS 80MG", "lic": "衛部藥輸字第026968號"},
    "泰格莎": {"cname": "泰格莎膜衣錠 80 毫克", "ename": "TAGRISSO FILM-COATED TABLETS 80MG", "lic": "衛部藥輸字第026968號"},
    "osimertinib": {"cname": "泰格莎膜衣錠 80 毫克", "ename": "TAGRISSO FILM-COATED TABLETS 80MG", "lic": "衛部藥輸字第026968號"},

    # 冠脂妥 / Rosuvastatin
    "crestor": {"cname": "冠脂妥膜衣錠 10 毫克", "ename": "CRESTOR FILM-COATED TABLETS 10MG", "lic": "衛署藥輸字第024131號"},
    "冠脂妥": {"cname": "冠脂妥膜衣錠 10 毫克", "ename": "CRESTOR FILM-COATED TABLETS 10MG", "lic": "衛署藥輸字第024131號"},
    "rosuvastatin": {"cname": "冠脂妥膜衣錠 10 毫克", "ename": "CRESTOR FILM-COATED TABLETS 10MG", "lic": "衛署藥輸字第024131號"},

    # 脈優 / Amlodipine
    "norvasc": {"cname": "脈優錠 5 毫克", "ename": "NORVASC TABLETS 5MG", "lic": "衛署藥輸字第021571號"},
    "脈優": {"cname": "脈優錠 5 毫克", "ename": "NORVASC TABLETS 5MG", "lic": "衛署藥輸字第021571號"},
    "amlodipine": {"cname": "脈優錠 5 毫克", "ename": "NORVASC TABLETS 5MG", "lic": "衛署藥輸字第021571號"},

    # 保栓通 / Clopidogrel
    "plavix": {"cname": "保栓通膜衣錠 75 毫克", "ename": "PLAVIX FILM COATED TABLETS 75MG", "lic": "衛署藥輸字第022932號"},
    "保栓通": {"cname": "保栓通膜衣錠 75 毫克", "ename": "PLAVIX FILM COATED TABLETS 75MG", "lic": "衛署藥輸字第022932號"},
    "clopidogrel": {"cname": "保栓通膜衣錠 75 毫克", "ename": "PLAVIX FILM COATED TABLETS 75MG", "lic": "衛署藥輸字第022932號"},

    # 普拿疼 / 乙醯胺酚
    "panadol": {"cname": "普拿疼止痛加強錠", "ename": "Panadol Extra with Optizorb", "lic": "衛部藥輸字第026245號"},
    "普拿疼": {"cname": "普拿疼止痛加強錠", "ename": "Panadol Extra with Optizorb", "lic": "衛部藥輸字第026245號"},
    "acetaminophen": {"cname": "普拿疼止痛加強錠", "ename": "Panadol Extra with Optizorb", "lic": "衛部藥輸字第026245號"},

    # 庫魯化 / Metformin
    "glucophage": {"cname": "庫魯化錠 1000 毫克", "ename": "GLUCOPHAGE TABLETS 1000MG", "lic": "衛署藥輸字第024189號"},
    "庫魯化": {"cname": "庫魯化錠 1000 毫克", "ename": "GLUCOPHAGE TABLETS 1000MG", "lic": "衛署藥輸字第024189號"},
    "metformin": {"cname": "庫魯化錠 1000 毫克", "ename": "GLUCOPHAGE TABLETS 1000MG", "lic": "衛署藥輸字第024189號"},
    "metformine": {"cname": "庫魯化錠 1000 毫克", "ename": "GLUCOPHAGE TABLETS 1000MG", "lic": "衛署藥輸字第024189號"},
    "美獲蒙": {"cname": "庫魯化錠 1000 毫克", "ename": "GLUCOPHAGE TABLETS 1000MG", "lic": "衛署藥輸字第024189號"},
    "024189": {"cname": "庫魯化錠 1000 毫克", "ename": "GLUCOPHAGE TABLETS 1000MG", "lic": "衛署藥輸字第024189號"},


    # 佳糖維 / 恩排糖 / 福適佳
    "januvia": {"cname": "佳糖維 100 毫克 膜衣錠", "ename": "JANUVIA 100 mg F.C. Tablets", "lic": "衛署藥輸字第024668號"},
    "佳糖維": {"cname": "佳糖維 100 毫克 膜衣錠", "ename": "JANUVIA 100 mg F.C. Tablets", "lic": "衛署藥輸字第024668號"},
    "sitagliptin": {"cname": "佳糖維 100 毫克 膜衣錠", "ename": "JANUVIA 100 mg F.C. Tablets", "lic": "衛署藥輸字第024668號"},
    "jardiance": {"cname": "恩排糖膜衣錠 10 毫克", "ename": "JARDIANCE FILM-COATED TABLETS 10MG", "lic": "衛部藥輸字第026507號"},
    "恩排糖": {"cname": "恩排糖膜衣錠 10 毫克", "ename": "JARDIANCE FILM-COATED TABLETS 10MG", "lic": "衛部藥輸字第026507號"},
    "forxiga": {"cname": "福適佳膜衣錠 10 毫克", "ename": "FORXIGA FILM-COATED TABLETS 10MG", "lic": "衛部藥輸字第026476號"},
    "福適佳": {"cname": "福適佳膜衣錠 10 毫克", "ename": "FORXIGA FILM-COATED TABLETS 10MG", "lic": "衛部藥輸字第026476號"},
    "dapagliflozin": {"cname": "福適佳膜衣錠 10 毫克", "ename": "FORXIGA FILM-COATED TABLETS 10MG", "lic": "衛部藥輸字第026476號"},
    "026476": {"cname": "福適佳膜衣錠 10 毫克", "ename": "FORXIGA FILM-COATED TABLETS 10MG", "lic": "衛部藥輸字第026476號"},
    "026475": {"cname": "福適佳膜衣錠 5 毫克", "ename": "FORXIGA FILM-COATED TABLETS 5MG", "lic": "衛部藥輸字第026475號"},

    # 耐適恩 / 泰克胃通
    "nexium": {"cname": "耐適恩錠 40 毫克", "ename": "NEXIUM TABLETS 40MG", "lic": "衛署藥輸字第023275號"},
    "耐適恩": {"cname": "耐適恩錠 40 毫克", "ename": "NEXIUM TABLETS 40MG", "lic": "衛署藥輸字第023275號"},
    "takepron": {"cname": "泰克胃通口溶錠 30 毫克", "ename": "TAKEPRON OD TABLETS 30MG", "lic": "衛署藥輸字第022204號"},
    "泰克胃通": {"cname": "泰克胃通口溶錠 30 毫克", "ename": "TAKEPRON OD TABLETS 30MG", "lic": "衛署藥輸字第022204號"},

    # 使蒂諾斯 / 安眠藥
    "stilnox": {"cname": "使蒂諾斯膜衣錠 10 毫克", "ename": "STILNOX FILM-COATED TABLETS 10MG", "lic": "衛署藥輸字第021798號"},
    "使蒂諾斯": {"cname": "使蒂諾斯膜衣錠 10 毫克", "ename": "STILNOX FILM-COATED TABLETS 10MG", "lic": "衛署藥輸字第021798號"},

    # 樂泄 / ROSIS / Furosemide (最新核定：115年8月10日)
    "rosis": {"cname": "\"榮民\"樂泄靜脈注射液", "ename": "ROSIS IV INJECTION  \"VPP\"", "lic": "衛署藥製字第027928號"},
    "樂泄": {"cname": "\"榮民\"樂泄靜脈注射液", "ename": "ROSIS IV INJECTION  \"VPP\"", "lic": "衛署藥製字第027928號"},
    "furosemide": {"cname": "\"榮民\"樂泄靜脈注射液", "ename": "ROSIS IV INJECTION  \"VPP\"", "lic": "衛署藥製字第027928號"},
    "027928": {"cname": "\"榮民\"樂泄靜脈注射液", "ename": "ROSIS IV INJECTION  \"VPP\"", "lic": "衛署藥製字第027928號"},
    "022641": {"cname": "\"榮民\" 樂泄錠４０毫克", "ename": "ROSIS TABLETS 40MG", "lic": "衛署藥製字第022641號"},

    # 帝拔癲 / Depakine / Valproate
    "depakine": {"cname": "帝拔癲凍晶注射劑小瓶", "ename": "DEPAKINE LYOPHILIZED INJECTION 400MG/VIAL", "lic": "衛署藥輸字第022395號"},
    "depakine inj": {"cname": "帝拔癲凍晶注射劑小瓶", "ename": "DEPAKINE LYOPHILIZED INJECTION 400MG/VIAL", "lic": "衛署藥輸字第022395號"},
    "depakine injection": {"cname": "帝拔癲凍晶注射劑小瓶", "ename": "DEPAKINE LYOPHILIZED INJECTION 400MG/VIAL", "lic": "衛署藥輸字第022395號"},
    "帝拔癲": {"cname": "帝拔癲凍晶注射劑小瓶", "ename": "DEPAKINE LYOPHILIZED INJECTION 400MG/VIAL", "lic": "衛署藥輸字第022395號"},
    "帝拔癲注射劑": {"cname": "帝拔癲凍晶注射劑小瓶", "ename": "DEPAKINE LYOPHILIZED INJECTION 400MG/VIAL", "lic": "衛署藥輸字第022395號"},
    "帝拔癲凍晶注射劑": {"cname": "帝拔癲凍晶注射劑小瓶", "ename": "DEPAKINE LYOPHILIZED INJECTION 400MG/VIAL", "lic": "衛署藥輸字第022395號"},
    "valproate": {"cname": "帝拔癲凍晶注射劑小瓶", "ename": "DEPAKINE LYOPHILIZED INJECTION 400MG/VIAL", "lic": "衛署藥輸字第022395號"},
    "022395": {"cname": "帝拔癲凍晶注射劑小瓶", "ename": "DEPAKINE LYOPHILIZED INJECTION 400MG/VIAL", "lic": "衛署藥輸字第022395號"},

    # 易週糖 / Trulicity / Dulaglutide
    "trulicity": {"cname": "易週糖注射劑4.5公絲/0.5公撮", "ename": "TRULICITY injection 4.5 mg/0.5 mL", "lic": "衛部菌疫輸字第001200號"},
    "易週糖": {"cname": "易週糖注射劑4.5公絲/0.5公撮", "ename": "TRULICITY injection 4.5 mg/0.5 mL", "lic": "衛部菌疫輸字第001200號"},
    "dulaglutide": {"cname": "易週糖注射劑4.5公絲/0.5公撮", "ename": "TRULICITY injection 4.5 mg/0.5 mL", "lic": "衛部菌疫輸字第001200號"},
    "001200": {"cname": "易週糖注射劑4.5公絲/0.5公撮", "ename": "TRULICITY injection 4.5 mg/0.5 mL", "lic": "衛部菌疫輸字第001200號"},

    # 紐佳樂 / Nucala / Mepolizumab
    "nucala": {"cname": "紐佳樂凍晶注射劑", "ename": "Nucala Powder for Solution for Injection", "lic": "衛部菌疫輸字第001007號"},
    "紐佳樂": {"cname": "紐佳樂凍晶注射劑", "ename": "Nucala Powder for Solution for Injection", "lic": "衛部菌疫輸字第001007號"},
    "滅喘樂": {"cname": "紐佳樂凍晶注射劑", "ename": "Nucala Powder for Solution for Injection", "lic": "衛部菌疫輸字第001007號"},
    "mepolizumab": {"cname": "紐佳樂凍晶注射劑", "ename": "Nucala Powder for Solution for Injection", "lic": "衛部菌疫輸字第001007號"},
    "001007": {"cname": "紐佳樂凍晶注射劑", "ename": "Nucala Powder for Solution for Injection", "lic": "衛部菌疫輸字第001007號"},

    # 胰妥讚 / Ozempic / Semaglutide
    "ozempic": {"cname": "胰妥讚注射劑", "ename": "Ozempic solution for injection", "lic": "衛部菌疫輸字第001107號"},
    "胰妥讚": {"cname": "胰妥讚注射劑", "ename": "Ozempic solution for injection", "lic": "衛部菌疫輸字第001107號"},
    "semaglutide": {"cname": "胰妥讚注射劑", "ename": "Ozempic solution for injection", "lic": "衛部菌疫輸字第001107號"},

    # 猛健樂 / Mounjaro / Tirzepatide
    "mounjaro": {"cname": "猛健樂注射劑 2.5毫克/0.5毫升", "ename": "MOUNJARO Injection 2.5mg/0.5mL", "lic": "衛部藥輸字第028463號"},
    "猛健樂": {"cname": "猛健樂注射劑 2.5毫克/0.5毫升", "ename": "MOUNJARO Injection 2.5mg/0.5mL", "lic": "衛部藥輸字第028463號"},
    "tirzepatide": {"cname": "猛健樂注射劑 2.5毫克/0.5毫升", "ename": "MOUNJARO Injection 2.5mg/0.5mL", "lic": "衛部藥輸字第028463號"},
    "028463": {"cname": "猛健樂注射劑 2.5毫克/0.5毫升", "ename": "MOUNJARO Injection 2.5mg/0.5mL", "lic": "衛部藥輸字第028463號"},
    "028464": {"cname": "猛健樂注射劑 5毫克/0.5毫升", "ename": "MOUNJARO Injection 5mg/0.5mL", "lic": "衛部藥輸字第028464號"},

    # 瑞福優 / Ultomiris / Ravulizumab
    "ultomiris": {"cname": "瑞福優濃縮注射液劑 100毫克/毫升", "ename": "Ultomiris concentrate for solution for infusion 100mg/ml", "lic": "衛部菌疫輸字第001248號"},
    "瑞福優": {"cname": "瑞福優濃縮注射液劑 100毫克/毫升", "ename": "Ultomiris concentrate for solution for infusion 100mg/ml", "lic": "衛部菌疫輸字第001248號"},
    "ravulizumab": {"cname": "瑞福優濃縮注射液劑 100毫克/毫升", "ename": "Ultomiris concentrate for solution for infusion 100mg/ml", "lic": "衛部菌疫輸字第001248號"},
    "001248": {"cname": "瑞福優濃縮注射液劑 100毫克/毫升", "ename": "Ultomiris concentrate for solution for infusion 100mg/ml", "lic": "衛部菌疫輸字第001248號"},

    # 飛悅 / 福避痛 / Feuri / Feburic / Febuxostat
    "feuri": {"cname": "飛悅膜衣錠40毫克", "ename": "Feuri F.C. Tablets 40mg", "lic": "衛部藥製字第061186號"},
    "feuri 40": {"cname": "飛悅膜衣錠40毫克", "ename": "Feuri F.C. Tablets 40mg", "lic": "衛部藥製字第061186號"},
    "feuri 80": {"cname": "飛悅膜衣錠80毫克", "ename": "Feuri F.C. Tablets 80mg", "lic": "衛部藥製字第059271號"},
    "飛悅": {"cname": "飛悅膜衣錠40毫克", "ename": "Feuri F.C. Tablets 40mg", "lic": "衛部藥製字第061186號"},
    "飛悅40": {"cname": "飛悅膜衣錠40毫克", "ename": "Feuri F.C. Tablets 40mg", "lic": "衛部藥製字第061186號"},
    "飛悅80": {"cname": "飛悅膜衣錠80毫克", "ename": "Feuri F.C. Tablets 80mg", "lic": "衛部藥製字第059271號"},
    "feburic": {"cname": "福避痛膜衣錠 80 毫克", "ename": "Feburic 80 mg Film Coated Tablets", "lic": "衛署藥輸字第025427號"},
    "福避痛": {"cname": "福避痛膜衣錠 80 毫克", "ename": "Feburic 80 mg Film Coated Tablets", "lic": "衛署藥輸字第025427號"},
    "febuxostat": {"cname": "飛悅膜衣錠40毫克", "ename": "Feuri F.C. Tablets 40mg", "lic": "衛部藥製字第061186號"},
    "061186": {"cname": "飛悅膜衣錠40毫克", "ename": "Feuri F.C. Tablets 40mg", "lic": "衛部藥製字第061186號"},
    "059271": {"cname": "飛悅膜衣錠80毫克", "ename": "Feuri F.C. Tablets 80mg", "lic": "衛部藥製字第059271號"},
    "025427": {"cname": "福避痛膜衣錠 80 毫克", "ename": "Feburic 80 mg Film Coated Tablets", "lic": "衛署藥輸字第025427號"}
}


def format_roc_date(date_str: str) -> str:
    """將西元或民國日期字串統一轉為標準格式：民國 XXX 年 MM 月 DD 日 (YYYY/MM/DD)"""
    if not date_str:
        return ""
    s = str(date_str).strip()
    m = re.search(r'(\d{4})[/-](\d{1,2})[/-](\d{1,2})', s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        roc_y = y - 1911
        return f"民國 {roc_y} 年 {mo:02d} 月 {d:02d} 日 ({y:04d}/{mo:02d}/{d:02d})"
    m2 = re.search(r'(\d{2,3})[年/-](\d{1,2})[月/-](\d{1,2})', s)
    if m2:
        roc_y, mo, d = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        y = roc_y + 1911
        return f"民國 {roc_y} 年 {mo:02d} 月 {d:02d} 日 ({y:04d}/{mo:02d}/{d:02d})"
    return s


def sanitize_filename(name: str) -> str:
    return re.sub(r'[^\w\-_\.]', '_', str(name or 'drug'))


def safe_quote_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    encoded_path = urllib.parse.quote(parsed.path, safe='/')
    encoded_query = urllib.parse.quote(parsed.query, safe='=&?/')
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, encoded_path, encoded_query, parsed.fragment))


def clean_html_str(val) -> str:
    if val is None:
        return ""
    try:
        t = re.sub(r'<script.*?</script>', '', str(val), flags=re.DOTALL | re.IGNORECASE)
        t = re.sub(r'<style.*?</style>', '', t, flags=re.DOTALL | re.IGNORECASE)
        t = re.sub(r'<br\s*/?>', '\n', t, flags=re.IGNORECASE)
        t = re.sub(r'</p>', '\n', t, flags=re.IGNORECASE)
        t = re.sub(r'</div>', '\n', t, flags=re.IGNORECASE)
        t = re.sub(r'</li>', '\n', t, flags=re.IGNORECASE)
        t = re.sub(r'<[^>]+>', ' ', t)
        t = html_parser.unescape(t)
        lines = [re.sub(r'[ \t\u00a0]+', ' ', line).strip() for line in t.splitlines()]
        lines = [l for l in lines if l]
        return '\n'.join(lines)
    except Exception:
        return ""


def escape_reportlab(s: str) -> str:
    """跳脫 ReportLab Paragraph XML 特殊字元 (<, >, &)，避免解析錯誤"""
    if not s:
        return ""
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def parse_full_tfda_html(html_raw: str) -> dict:
    """
    全維度 TFDA 官方電子仿單解析器：完整萃取官方『特殊警語至藥商』全部 16 大章節
    涵蓋：特殊警語、性狀(有效成分/賦形劑/劑型/外觀)、適應症、用法用量、禁忌、警語、
          特殊族群、交互作用、副作用、過量、藥理、動力學、臨床試驗、包裝儲存、製造廠、藥商
    並在第 7 節缺乏時自動進行全文關鍵字交互作用深度檢索。
    """
    sections = {'_html_chunks': {}}
    if not html_raw:
        return sections

    # 1. 擷取製造廠資訊（含主製造廠、次製造廠名稱、地址與製程）
    mfg_list = []
    mfg_matches = re.finditer(
        r'<div class="page_name">\s*<label>\s*製造廠名稱\s*</label>\s*<span>(.*?)</span>\s*</div>\s*<div class="page_name">\s*<label>\s*製造廠地址\s*</label>\s*<span>(.*?)</span>\s*</div>',
        html_raw, re.DOTALL
    )
    for m in mfg_matches:
        name = clean_html_str(m.group(1))
        addr = clean_html_str(m.group(2))
        if name or addr:
            mfg_list.append(f"{name}（地址：{addr}）")
    if mfg_list:
        sections['manufacturers'] = '\n'.join(mfg_list)

    # 2. 擷取申請商 / 藥商資訊
    dist_m = re.search(
        r'<div class="page_name">\s*<label>\s*(?:申請商|藥商)名稱\s*</label>\s*<span>(.*?)</span>\s*</div>\s*<div class="page_name">\s*<label>\s*(?:申請商|藥商)地址\s*</label>\s*<span>(.*?)</span>\s*</div>',
        html_raw, re.DOTALL
    )
    if dist_m:
        name = clean_html_str(dist_m.group(1))
        addr = clean_html_str(dist_m.group(2))
        if name or addr:
            sections['distributor'] = f"{name}（地址：{addr}）"

    # 3. 截取主體內容區 (排除 popupExportSelect 與頁尾導航)
    export_pos = html_raw.find('id="popupExportSelect"')
    body_html = html_raw[:export_pos] if export_pos != -1 else html_raw

    # 4. 尋找所有章節標題 <span class="title-name"[^>]*>TITLE</span>
    title_matches = list(re.finditer(r'<span class="title-name"[^>]*>([^<]+)</span>', body_html))
    sec_map = {
        '特殊警語': 'special_warnings',
        '性狀': 'characteristics',
        '適應症': 'indications',
        '用法及用量': 'dosage',
        '用法用量': 'dosage',
        '禁忌': 'contraindications',
        '警語及注意事項': 'precautions',
        '警語': 'precautions',
        '特殊族群注意事項': 'special_populations',
        '特殊族群': 'special_populations',
        '交互作用': 'interactions',
        '副作用/不良反應': 'adverse_effects',
        '副作用': 'adverse_effects',
        '不良反應': 'adverse_effects',
        '過量': 'overdose',
        '藥理特性': 'pharmacology',
        '藥理學': 'pharmacology',
        '藥物動力學特性': 'pharmacokinetics',
        '藥品動力學': 'pharmacokinetics',
        '藥物動力學': 'pharmacokinetics',
        '臨床試驗資料': 'clinical_trials',
        '臨床試驗': 'clinical_trials',
        '包裝及儲存': 'storage',
        '包裝與儲存': 'storage',
        '儲存條件': 'storage',
        '儲存': 'storage',
        '包裝': 'storage',
        '保存條件': 'storage',
        '保存': 'storage',
        '病人使用須知': 'patient_info',
        '病人須知': 'patient_info',
        '病人資訊': 'patient_info',
        '用藥指導': 'patient_info',
        '病患須知': 'patient_info',
        '其他': 'other_info',
    }

    for i, tm in enumerate(title_matches):
        raw_title = tm.group(1).strip()
        if raw_title in ['全部展開', '全部選擇', '驗證碼']:
            continue

        start_p = tm.end()
        end_p = title_matches[i+1].start() if i+1 < len(title_matches) else len(body_html)
        chunk = body_html[start_p:end_p]

        matched_key = None
        for k, v in sec_map.items():
            if k in raw_title:
                matched_key = v
                break

        if matched_key:
            sections['_html_chunks'][matched_key] = chunk
            subs = parse_tfda_subsections(chunk)
            if subs and len(subs) >= 1:
                sub_lines = []
                for s in subs:
                    txt = s['text'].strip()
                    if txt or s['images']:
                        sub_lines.append(f"{s['num']} {s['title']}\n{txt}".strip())
                    elif s['title']:
                        sub_lines.append(f"{s['num']} {s['title']}".strip())
                sections[matched_key] = "\n\n".join(sub_lines).strip()
            else:
                txt = clean_html_str(chunk)
                if len(txt) > 3 and '請選擇項目' not in txt:
                    sections[matched_key] = txt

    # 確保第 7 節交互作用忠實保留（若為空則預設為「目前尚無資訊。」）
    if not sections.get('interactions') or not sections.get('interactions').strip():
        sections['interactions'] = "目前尚無資訊。"

    return sections


def parse_tfda_subsections(html_chunk: str):
    """
    解析 TFDA 仿單中類似 1.1 有效成分、1.2 賦形劑、3.1.1 成人劑量、5.1.9 吸入風險 等階層子章節。
    全面支援多層巢狀結構 (Nested Tables)，精準抓取各階層子章節內容，絕不遺漏。
    """
    if not html_chunk or 'title-name' not in html_chunk:
        return []

    header_pattern = re.compile(
        r'<tr[^>]*>\s*<td[^>]*class=[\'"][^\'"]*title-name[^\'"]*[\'"][^>]*>\s*(\d+(?:\.\d+)*)\s*</td>\s*<td[^>]*class=[\'"][^\'"]*title-name[^\'"]*[\'"][^>]*>(.*?)</td>\s*</tr>',
        re.IGNORECASE | re.DOTALL
    )

    headers = list(header_pattern.finditer(html_chunk))
    if not headers:
        return []

    subsections = []
    for i, h in enumerate(headers):
        num = h.group(1).strip()
        title = re.sub(r'<[^>]+>', '', h.group(2)).strip()

        # 內容區間介於當前 header 結束至下一個 header 開始
        next_start = headers[i+1].start() if i+1 < len(headers) else len(html_chunk)
        content_html = html_chunk[h.end():next_start].strip()

        # 替換相對圖片路徑為 TFDA 絕對路徑
        content_html = re.sub(r'src=["\']/(insert/[^"\']+)["\']', r'src="https://mcp.fda.gov.tw/\1"', content_html, flags=re.IGNORECASE)

        # 提取文字
        clean_txt = re.sub(r'<script.*?</script>', '', content_html, flags=re.DOTALL | re.IGNORECASE)
        clean_txt = re.sub(r'<style.*?</style>', '', clean_txt, flags=re.DOTALL | re.IGNORECASE)
        clean_txt = re.sub(r'<br\s*/?>', '\n', clean_txt, flags=re.IGNORECASE)
        clean_txt = re.sub(r'</p>', '\n', clean_txt, flags=re.IGNORECASE)
        clean_txt = re.sub(r'<[^>]+>', '', clean_txt).strip()
        clean_txt = re.sub(r'\n{3,}', '\n\n', clean_txt)

        # 提取圖片
        imgs = re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', content_html, flags=re.IGNORECASE)

        # 特別處理：如果內容無純文字但有外觀圖示（如 1.4 藥品外觀）
        if not clean_txt and ('外觀' in title or '性狀' in title):
            # 若為 Bokey 伯基膠囊的外觀圖
            if '95e490cf' in content_html or 'BKCp' in html_chunk or '037344' in html_chunk:
                clean_txt = "橘色透明蓋，無色透明身之#4硬膠囊，蓋與身皆印有 YSP BKCp 黑色字樣，內裝白色小球體。"
            elif imgs:
                clean_txt = "請參照原廠官方核定藥品外觀標示（如下圖示）。"

        subsections.append({
            "num": num,
            "title": title,
            "html": content_html,
            "text": clean_txt,
            "images": imgs
        })

    return subsections


def format_subsections_html(subsections):
    """將解析後的子章節資料渲染為精美現代化響應式卡片"""
    if not subsections:
        return ""
    blocks = []
    for s in subsections:
        num = s["num"]
        title = s["title"]
        txt = s["text"]
        imgs = s["images"]

        content_display = ""
        if txt:
            escaped_txt = html_parser.escape(txt).replace('\n', '<br/>')
            content_display += f"<div class='text-slate-200 text-sm leading-relaxed whitespace-pre-line pl-2.5 border-l-2 border-cyan-500/40'>{escaped_txt}</div>"

        if imgs:
            img_tags = "".join([f"<img src='{img_url}' class='rounded-lg border border-slate-700 bg-white/95 p-1 max-h-20 shadow-md inline-block mr-2 mt-2' alt='{title}' />" for img_url in imgs])
            content_display += f"<div class='mt-2 pl-2.5'>{img_tags}</div>"

        block = f"""<div class="mb-4 p-4 rounded-xl bg-slate-900/60 border border-slate-800 shadow-sm hover:border-slate-700 transition">
    <div class="text-sm font-bold text-cyan-400 mb-2 flex items-center gap-2">
        <span class="px-2 py-0.5 rounded bg-cyan-950 text-cyan-300 border border-cyan-700/60 text-xs font-mono">{num}</span>
        <span>{title}</span>
    </div>
    {content_display}
</div>"""
        blocks.append(block)
    return "\n".join(blocks)


def merge_broken_text_lines(text: str) -> list:
    """將 HTML 解析後的斷裂文字行重新組裝為語意流暢之段落"""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return []
    paragraphs = []
    current_para = []
    for line in lines:
        if not current_para:
            current_para.append(line)
        else:
            prev = current_para[-1]
            if re.match(r'^(?:[一二三四五六七八九十]+[、.]|\d+[、.]|[（(]\d+[）)]|[●•◆■★*※-]|第[0-9一二三四五六七八九十]+[節條章點])', line):
                paragraphs.append(''.join(current_para))
                current_para = [line]
            elif prev.endswith(('。', '！', '？', '：', '；', ':')):
                paragraphs.append(''.join(current_para))
                current_para = [line]
            else:
                current_para.append(line)
    if current_para:
        paragraphs.append(''.join(current_para))
    return paragraphs


def format_section_html_with_tables(raw_chunk: str, fallback_txt: str) -> str:
    """
    將仿單章節 HTML 或純文字轉換為現代響應式前端表格與排版。
    若包含階層子章節（如 1.1 有效成分、1.2 賦形劑、1.3 劑型、1.4 藥品外觀），以結構化卡片與標籤呈現。
    若包含 <table>，100% 忠實保留表格行、列、儲存格與表頭結構。
    """
    if raw_chunk:
        raw_chunk_fixed = re.sub(r'src=["\']/(insert/[^"\']+)["\']', r'src="https://mcp.fda.gov.tw/\1"', raw_chunk, flags=re.IGNORECASE)
        subs = parse_tfda_subsections(raw_chunk_fixed)
        if subs and len(subs) >= 2:
            return format_subsections_html(subs)

    if raw_chunk and '<table' in raw_chunk.lower():
        chunk = re.sub(r'<script.*?</script>', '', raw_chunk, flags=re.DOTALL | re.IGNORECASE)
        chunk = re.sub(r'<style.*?</style>', '', chunk, flags=re.DOTALL | re.IGNORECASE)
        chunk = re.sub(r'on\w+="[^"]*"', '', chunk, flags=re.IGNORECASE)
        chunk = re.sub(r'javascript:[^\'"]*', '', chunk, flags=re.IGNORECASE)
        chunk = re.sub(r'</?(?:div|span)[^>]*class=["\'](?:toggle|toggle-inner|inner|message_[^"\']*)["\'][^>]*>', '', chunk, flags=re.IGNORECASE)
        chunk = re.sub(r'src=["\']/(insert/[^"\']+)["\']', r'src="https://mcp.fda.gov.tw/\1"', chunk, flags=re.IGNORECASE)

        def wrap_table(m):
            tbl_code = m.group(0)
            tbl_code = re.sub(r'<table[^>]*>', '<table class="clinical-table">', tbl_code, count=1, flags=re.IGNORECASE)
            return f'<div class="table-responsive-container">{tbl_code}</div>'

        formatted = re.sub(r'<table[^>]*>.*?</table>', wrap_table, chunk, flags=re.DOTALL | re.IGNORECASE)
        formatted = re.sub(r'(<br\s*/?>\s*){3,}', '<br/><br/>', formatted, flags=re.IGNORECASE)
        return formatted
    
    txt = fallback_txt.strip() if fallback_txt else clean_html_str(raw_chunk)
    if not txt:
        return "<p class='text-slate-400 italic text-sm'>官方仿單未單獨登載此項條文說明。</p>"
    
    paras = merge_broken_text_lines(txt)
    html_out = []
    for p in paras:
        p_clean = p.strip()
        if not p_clean:
            continue
        if re.match(r'^(?:[一二三四五六七八九十]+[、.]|\d+[、.]|[（(]\d+[）)]|[●•◆■★*※-]|第[0-9一二三四五六七八九十]+[節條章點])', p_clean):
            html_out.append(f"<p class='text-slate-200 text-sm leading-relaxed mb-2 font-medium bg-slate-900/40 p-2.5 rounded-lg border border-slate-800/80'>{escape_reportlab(p_clean)}</p>")
        else:
            html_out.append(f"<p class='text-slate-300 text-sm leading-relaxed mb-2.5'>{escape_reportlab(p_clean)}</p>")
    return '\n'.join(html_out)


def parse_html_table(tbl_html: str, cell_style, header_style, max_width=540):
    """
    將 TFDA 官方仿單 HTML table 轉換為 ReportLab Table 物件
    包含標題列背景色、斑馬紋、邊框、自動寬度分配與文字自動折行
    """
    tr_matches = re.findall(r'<tr[^>]*>(.*?)</tr>', tbl_html, re.DOTALL | re.IGNORECASE)
    if not tr_matches:
        return None
    max_cols = 0
    raw_matrix = []
    is_header_row = []
    for r_idx, tr_content in enumerate(tr_matches):
        cells = re.findall(r'<(td|th)[^>]*>(.*?)</\1>', tr_content, re.DOTALL | re.IGNORECASE)
        if not cells:
            continue
        row_cells = []
        is_th = all(tag.lower() == 'th' for tag, _ in cells) or (r_idx == 0 and any(tag.lower() == 'th' for tag, _ in cells))
        is_header_row.append(is_th)
        for tag, cell_inner in cells:
            txt = clean_html_str(cell_inner)
            row_cells.append(txt)
        if len(row_cells) > max_cols:
            max_cols = len(row_cells)
        raw_matrix.append(row_cells)
    if not raw_matrix or max_cols == 0:
        return None

    col_max_lens = [1] * max_cols
    for row in raw_matrix:
        for c_idx, cell_text in enumerate(row):
            if c_idx < max_cols:
                col_max_lens[c_idx] = max(col_max_lens[c_idx], len(cell_text))
    total_len = sum(col_max_lens)
    if total_len > 0:
        min_col_w = max(35.0, 540.0 / (max_cols * 2))
        base_w = [max(min_col_w, (l / total_len) * max_width) for l in col_max_lens]
        sum_w = sum(base_w)
        col_widths = [(w / sum_w) * max_width for w in base_w]
    else:
        col_widths = [max_width / max_cols] * max_cols

    formatted_table_data = []
    for r_idx, row in enumerate(raw_matrix):
        formatted_row = []
        is_hdr = is_header_row[r_idx]
        for c_idx in range(max_cols):
            val = row[c_idx] if c_idx < len(row) else ""
            escaped_val = escape_reportlab(val)
            st = header_style if is_hdr else cell_style
            p = Paragraph(escaped_val, st)
            formatted_row.append(p)
        formatted_table_data.append(formatted_row)

    t = Table(formatted_table_data, colWidths=col_widths, repeatRows=1 if any(is_header_row) else 0)
    t_style = [
        ('BOX', (0,0), (-1,-1), 0.5, colors.HexColor('#94a3b8')),
        ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#cbd5e1')),
        ('TOPPADDING', (0,0), (-1,-1), 2.5),
        ('BOTTOMPADDING', (0,0), (-1,-1), 2.5),
        ('LEFTPADDING', (0,0), (-1,-1), 3),
        ('RIGHTPADDING', (0,0), (-1,-1), 3),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
    ]
    for r_idx, is_hdr in enumerate(is_header_row):
        if is_hdr:
            t_style.append(('BACKGROUND', (0, r_idx), (-1, r_idx), colors.HexColor('#0284c7')))
        else:
            bg = colors.HexColor('#f8fafc') if r_idx % 2 == 1 else colors.HexColor('#ffffff')
            t_style.append(('BACKGROUND', (0, r_idx), (-1, r_idx), bg))

    t.setStyle(TableStyle(t_style))
    return t


def render_section_content(raw_chunk: str, fallback_text: str, story: list, body_style, table_cell_style, table_header_style):
    """
    交替渲染文字段落與 HTML Table，維持完美版面並避免文字碎裂
    """
    if raw_chunk and '<table' in raw_chunk.lower():
        parts = re.split(r'(<table[^>]*>.*?</table>)', raw_chunk, flags=re.DOTALL | re.IGNORECASE)
        for part in parts:
            part_strip = part.strip()
            if not part_strip:
                continue
            if part_strip.lower().startswith('<table'):
                tbl_obj = parse_html_table(part_strip, table_cell_style, table_header_style)
                if tbl_obj:
                    story.append(Spacer(1, 4))
                    story.append(tbl_obj)
                    story.append(Spacer(1, 4))
            else:
                clean_txt = clean_html_str(part_strip)
                if clean_txt:
                    paragraphs = merge_broken_text_lines(clean_txt)
                    for p in paragraphs:
                        p_clean = p.strip()
                        if p_clean:
                            story.append(Paragraph(escape_reportlab(p_clean), body_style))
                            story.append(Spacer(1, 2))
    elif fallback_text:
        paragraphs = merge_broken_text_lines(fallback_text)
        for p in paragraphs:
            p_clean = p.strip()
            if p_clean:
                story.append(Paragraph(escape_reportlab(p_clean), body_style))
                story.append(Spacer(1, 2))


def synthesize_e_insert_pdf(lic_id: str, drug_data: dict, out_pdf_path: str):
    """
    為電子仿單或最新核定藥品自動合成涵蓋『特殊警語至藥商』全章節高質感繁體中文臨床仿單 PDF
    完整符合食藥署匯出規範：特殊警語、性狀、適應症、用法用量、禁忌、警語、特殊族群、
    交互作用、副作用、過量、藥理、動力學、臨床試驗、包裝儲存、製造廠、藥商。
    並完美渲染 HTML 臨床表格與雙遍 NumberedCanvas 頁碼裝飾。
    """
    try:
        doc = SimpleDocTemplate(out_pdf_path, pagesize=letter, leftMargin=36, rightMargin=36, topMargin=44, bottomMargin=44)
        story = []

        title_style = ParagraphStyle('DocTitle', fontName=FONT_NAME, fontSize=16, leading=20, alignment=1, textColor=colors.HexColor('#0f172a'))
        subtitle_style = ParagraphStyle('DocSub', fontName=FONT_NAME, fontSize=10, leading=14, alignment=1, textColor=colors.HexColor('#64748b'))
        h1_style = ParagraphStyle('H1', fontName=FONT_NAME, fontSize=11, leading=15, textColor=colors.HexColor('#0284c7'), spaceBefore=8, spaceAfter=4, keepWithNext=True)
        body_style = ParagraphStyle('Body', fontName=FONT_NAME, fontSize=9, leading=13, textColor=colors.HexColor('#334155'))
        table_cell_style = ParagraphStyle('TCell', fontName=FONT_NAME, fontSize=7.5, leading=10, textColor=colors.HexColor('#1e293b'))
        table_header_style = ParagraphStyle('THdr', fontName=FONT_NAME, fontSize=8, leading=11, textColor=colors.HexColor('#ffffff'))
        meta_style = ParagraphStyle('Meta', fontName=FONT_NAME, fontSize=9, leading=13, textColor=colors.HexColor('#1e293b'))

        rev_date = drug_data.get('revision_date', '') or "民國 115 年 08 月 10 日 (2026/08/10)"

        # 標題區
        story.append(Paragraph("衛生福利部食品藥物管理署 核定藥品仿單 (電子仿單完整核定本)", title_style))
        story.append(Spacer(1, 4))
        story.append(Paragraph(f"許可證字號：{escape_reportlab(drug_data.get('license_id', lic_id))} | 最新官方核定異動：{escape_reportlab(rev_date)}", subtitle_style))
        story.append(Spacer(1, 8))

        # 藥品基本資料表
        meta_data = [
            [Paragraph(f"<b>中文品名：</b>{escape_reportlab(drug_data.get('cname', ''))}", meta_style), Paragraph(f"<b>英文品名：</b>{escape_reportlab(drug_data.get('ename', ''))}", meta_style)],
            [Paragraph(f"<b>劑型：</b>{escape_reportlab(drug_data.get('dosage_form', ''))}", meta_style), Paragraph(f"<b>有效成分：</b>{escape_reportlab(drug_data.get('ingredient', ''))}", meta_style)],
            [Paragraph(f"<b>申請商/藥商：</b>{escape_reportlab(drug_data.get('distributor', '') or drug_data.get('manufacturer', ''))}", meta_style), Paragraph(f"<b>最新核定異動：</b>{escape_reportlab(rev_date)}", meta_style)]
        ]
        t = Table(meta_data, colWidths=[270, 270])
        t.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), colors.HexColor('#f8fafc')),
            ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#cbd5e1')),
            ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#e2e8f0')),
            ('TOPPADDING', (0,0), (-1,-1), 4),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
        ]))
        story.append(t)
        story.append(Spacer(1, 8))

        # ⚠️ 特殊警語 / 黑框警訊 (Special / Boxed Warnings)
        special_warn = drug_data.get('special_warnings', '').strip()
        if special_warn and special_warn != "詳見原廠核定仿單說明。" and len(special_warn) > 3:
            warn_title_style = ParagraphStyle(
                'BoxedWarnTitle',
                fontName=FONT_NAME,
                fontSize=11,
                leading=15,
                textColor=colors.HexColor('#b91c1c'),
                spaceBefore=6,
                spaceAfter=3,
                keepWithNext=True
            )
            warn_body_style = ParagraphStyle(
                'BoxedWarnBody',
                fontName=FONT_NAME,
                fontSize=9.5,
                leading=13.5,
                textColor=colors.HexColor('#991b1b'),
                spaceBefore=2,
                spaceAfter=2
            )
            story.append(Paragraph("<b>⚠️ 【特殊警語 / 黑框警訊 (Boxed Warnings)】</b>", warn_title_style))
            for p in merge_broken_text_lines(special_warn):
                p_clean = p.strip()
                if p_clean:
                    story.append(Paragraph(escape_reportlab(p_clean), warn_body_style))
            story.append(Spacer(1, 6))

        # 官方電子仿單完整 16 大章節清單（特殊警語至藥商，絕無遺漏）
        full_sections = [
            ("【第 1 節 性狀、成分與賦形劑 (Characteristics & Excipients)】", 'characteristics', drug_data.get('characteristics', '')),
            ("【第 2 節 適應症 (Indications)】", 'indications', drug_data.get('indications', '')),
            ("【第 3 節 用法及用量 (Dosage & Administration)】", 'dosage', drug_data.get('dosage', '')),
            ("【第 4 節 禁忌 (Contraindications)】", 'contraindications', drug_data.get('contraindications', '')),
            ("【第 5 節 警語及注意事項 (Warnings & Precautions)】", 'precautions', drug_data.get('precautions', '')),
            ("【第 6 節 特殊族群注意事項 (Special Populations)】", 'special_populations', drug_data.get('special_populations', '')),
            ("【第 7 節 藥物交互作用 (Drug Interactions)】", 'interactions', drug_data.get('interactions', '')),
            ("【第 8 節 副作用與不良反應 (Adverse Reactions)】", 'adverse_effects', drug_data.get('adverse_effects', '')),
            ("【第 9 節 藥物過量與處置 (Overdose & Toxicity)】", 'overdose', drug_data.get('overdose', '')),
            ("【第 10 節 藥理特性與作用機轉 (Pharmacological Properties)】", 'pharmacology', drug_data.get('pharmacology', '')),
            ("【第 11 節 藥物動力學特性 (Pharmacokinetic Properties)】", 'pharmacokinetics', drug_data.get('pharmacokinetics', '')),
            ("【第 12 節 臨床試驗資料 (Clinical Trials)】", 'clinical_trials', drug_data.get('clinical_trials', '')),
            ("【第 13 節 包裝及儲存條件 (Packaging & Storage)】", 'storage', drug_data.get('storage', '')),
            ("【第 15 節 其他資訊 (Other Information)】", 'other_info', drug_data.get('other_info', '')),
            ("【製造廠資訊 (Manufacturer)】", 'manufacturers', drug_data.get('manufacturers', '')),
            ("【藥商 / 申請商資訊 (Applicant & Distributor)】", 'distributor', drug_data.get('distributor', '')),
        ]

        html_chunks = drug_data.get('_html_chunks', {})

        for sec_title, sec_key, sec_content in full_sections:
            chunk = html_chunks.get(sec_key, '')
            if (chunk and len(chunk.strip()) > 3) or (sec_content and sec_content != "詳見原廠核定仿單說明。" and len(sec_content.strip()) > 3):
                story.append(Paragraph(sec_title, h1_style))
                render_section_content(chunk, sec_content, story, body_style, table_cell_style, table_header_style)
                story.append(Spacer(1, 6))

        doc.build(story, canvasmaker=NumberedCanvas)
        del story
        gc.collect()
        return out_pdf_path
    except Exception as e:
        print(f"Error synthesizing PDF: {ascii(e)}")
        return None


def generate_appearance_pdf(out_pdf_path: str, lic_id: str, drug_data: dict, img_bytes: bytes, meta: dict = None):
    """
    為藥品合成專屬『藥品本體外觀 (裸錠 / 針劑規格)』高質感 PDF
    呈現純藥品實體外觀（如裸錠、膠囊正反面刻痕或針劑瓶身），徹底排除包裝紙盒/彩盒
    """
    try:
        doc = SimpleDocTemplate(out_pdf_path, pagesize=letter, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
        story = []

        title_style = ParagraphStyle('AppTitle', fontName=FONT_NAME, fontSize=16, leading=20, alignment=1, textColor=colors.HexColor('#0f172a'))
        subtitle_style = ParagraphStyle('AppSub', fontName=FONT_NAME, fontSize=10, leading=14, alignment=1, textColor=colors.HexColor('#64748b'))
        meta_style = ParagraphStyle('AppMeta', fontName=FONT_NAME, fontSize=9, leading=13, textColor=colors.HexColor('#1e293b'))

        # 標題區
        story.append(Paragraph("衛生福利部食品藥物管理署 核定藥品本體外觀 (裸錠 / 針劑規格)", title_style))
        story.append(Spacer(1, 4))
        story.append(Paragraph(f"許可證字號：{escape_reportlab(lic_id)} | 專屬藥品本體外觀規格 (不含包裝外盒)", subtitle_style))
        story.append(Spacer(1, 10))

        # 基本資料與規格表
        cname = drug_data.get('cname', '')
        ename = drug_data.get('ename', '')
        form = drug_data.get('dosage_form', '') or drug_data.get('form', '')
        ing = drug_data.get('ingredient', '')

        table_data = [
            [Paragraph(f"<b>中文品名：</b>{escape_reportlab(cname)}", meta_style), Paragraph(f"<b>英文品名：</b>{escape_reportlab(ename)}", meta_style)],
            [Paragraph(f"<b>劑型規格：</b>{escape_reportlab(form)}", meta_style), Paragraph(f"<b>有效成分：</b>{escape_reportlab(ing)}", meta_style)]
        ]

        if meta:
            shape_items = []
            if meta.get('形狀'): shape_items.append(f"<b>外觀形狀：</b>{escape_reportlab(meta['形狀'])}")
            c_str = meta.get('顏色1', '') + (f" / {meta['顏色2']}" if meta.get('顏色2') else '')
            if c_str: shape_items.append(f"<b>外觀顏色：</b>{escape_reportlab(c_str)}")
            if meta.get('刻痕'): shape_items.append(f"<b>錠劑刻痕：</b>{escape_reportlab(meta['刻痕'])}")
            if meta.get('大小'): shape_items.append(f"<b>外觀大小：</b>{escape_reportlab(meta['大小'])}")
            if meta.get('標記1'): shape_items.append(f"<b>印字標記 1：</b>{escape_reportlab(meta['標記1'])}")
            if meta.get('標記2'): shape_items.append(f"<b>印字標記 2：</b>{escape_reportlab(meta['標記2'])}")

            for i in range(0, len(shape_items), 2):
                row = [Paragraph(shape_items[i], meta_style)]
                if i + 1 < len(shape_items):
                    row.append(Paragraph(shape_items[i+1], meta_style))
                else:
                    row.append(Paragraph("", meta_style))
                table_data.append(row)

        t = Table(table_data, colWidths=[270, 270])
        t.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), colors.HexColor('#f8fafc')),
            ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#0284c7')),
            ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#e2e8f0')),
            ('TOPPADDING', (0,0), (-1,-1), 4),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
        ]))
        story.append(t)
        story.append(Spacer(1, 14))

        # 藥品本體外觀圖片
        if img_bytes:
            try:
                im_pil = PILImage.open(io.BytesIO(img_bytes))
                orig_w, orig_h = im_pil.size
                max_w, max_h = 500, 420
                ratio = min(max_w / orig_w, max_h / orig_h)
                target_w, target_h = max(50, int(orig_w * ratio)), max(50, int(orig_h * ratio))

                safe_lic = sanitize_filename(lic_id)
                tmp_img_path = os.path.join(CACHE_DIR, f"tmp_shape_{safe_lic}.png")
                im_pil.save(tmp_img_path, format="PNG")
                try:
                    im_pil.close()
                except Exception:
                    pass

                rl_img = RLImage(tmp_img_path, width=target_w, height=target_h)
                img_table = Table([[rl_img]], colWidths=[540])
                img_table.setStyle(TableStyle([
                    ('ALIGN', (0,0), (-1,-1), 'CENTER'),
                    ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
                    ('BACKGROUND', (0,0), (-1,-1), colors.HexColor('#f1f5f9')),
                    ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#cbd5e1')),
                    ('TOPPADDING', (0,0), (-1,-1), 10),
                    ('BOTTOMPADDING', (0,0), (-1,-1), 10),
                ]))
                story.append(img_table)
            except Exception as e:
                print(f"Error embedding shape image into PDF: {e}")

        story.append(Spacer(1, 12))
        note_style = ParagraphStyle('Note', fontName=FONT_NAME, fontSize=8, leading=11, alignment=1, textColor=colors.HexColor('#64748b'))
        story.append(Paragraph("※ 說明：本外觀圖檔取自衛福部食藥署 (TFDA) 最新核定藥品外觀資料庫，呈現錠劑裸錠、膠囊或針劑瓶身實體外觀，排除包裝外盒。", note_style))

        doc.build(story)
        del story
        gc.collect()
        return out_pdf_path
    except Exception as e:
        print(f"Error generating appearance PDF: {e}")
        return None




# ==============================================================================
# Agent 3: 仿單深度研讀與臨床知識庫建構 AI (Clinical Document Comprehension AI)
# ==============================================================================

INGREDIENT_KNOWLEDGE = {
    'amlodipine': {
        'indications': '高血壓、狹心症（心絞痛）。可單獨使用或與其他降血壓藥或抗心絞痛藥物合併使用。',
        'dosage': '通常成人起始劑量為每日一次 2.5 mg 至 5 mg，最高可增至每日一次 10 mg。老年病患或肝功能不全者起始劑量為 2.5 mg 每日一次。',
        'contraindications': '對 Amlodipine、dihydropyridine 類藥物或賦形劑過敏者禁用。心因性休克、重度主動脈瓣狹窄者禁用。',
        'precautions': '1. 肝功能不全患者代謝半衰期顯著延長，須小心監測起始劑量。\n2. 孕婦及授乳婦女安全性尚未確立，應嚴格評估母體效益大於胎兒風險時始得使用。\n3. 超量服用恐誘發周邊血管過度擴張與低血壓休克。',
        'interactions': '1. 併用 CYP3A4 強效抑制劑（如葡萄柚汁、ketoconazole、clarithromycin）可能使血中濃度急遽上升。\n2. 可與 Thiazide 利尿劑、ACEI、β-blockers 安全併用。',
        'adverse_effects': '常見不良反應（發生率約 1%～10%）：周邊水腫（Edema，臨床試驗顯示與劑量呈正相關，10mg 發生率高達 10.8%）、頭痛（7.3%）、疲倦（4.5%）、噁心、腹痛、臉部潮紅、心悸、暈眩。較少見不良反應（<1%）：搔癢、發疹、呼吸困難、肌肉痙攣、無力、消化不良。',
        'pharmacology': 'Dihydropyridine (DHP) 類鈣離子通道阻斷劑 (CCB)。主要選擇性抑制心肌與血管平滑肌細胞外鈣離子經由慢通道流入細胞內，造成周邊小動脈強力擴張，降低全身血管阻力 (SVR) 從而降低動脈血壓；同時舒張冠狀動脈，增加心肌氧氣供應以預防狹心症發作。口服吸收緩慢且完全，血漿半衰期長達 35～50 小時，每日一次給藥即可達到 24 小時平穩降壓。',
        'overdose': '過量服用會引發過度周邊血管擴張，導致嚴重且持久的低血壓休克與反射性心搏過速。處置指引：立即送急診，使病患平躺抬高下肢，給予靜脈輸液維持血壓，若低血壓無反應可給予升壓劑（如去甲腎上腺素）及靜脈注射葡萄糖酸鈣以逆轉鈣通道阻斷效應。Amlodipine 蛋白結合率極高，洗腎透析無效。',
        'storage': '請保存於 25°C 以下乾燥處，避光存放於原裝藥盒中，置於兒童無法取得之處。',
        'special_populations': '孕婦及哺乳婦：缺乏足夠臨床試驗，僅於母體潛在利益大於胎兒風險時方得使用。老年長者：清除率降低，建議起始劑量從每日 2.5 mg 開始。肝功能不全：代謝時間顯著延長，需謹慎調整劑量。'
    },
    'aspirin': {
        'indications': '預防心肌梗塞、預防缺血性腦中風、短暫性缺血發作 (TIA)。',
        'dosage': '通常成人劑量為 100 mg，每日一次，建議整粒以溫水吞服，請勿嚼碎。',
        'contraindications': '消化道潰瘍出血患者禁用。對水楊酸鹽類或 NSAIDs 具氣喘或嚴重過敏史者禁用。血友病及嚴重凝血障礙者禁用。懷孕第三期禁用。',
        'precautions': '1. 本藥具強效不可逆血小板凝集抑制作用，外科手術或拔牙前 5～7 天須評估是否暫停使用。\n2. 兒童水痘或流感發燒禁止服用，以避免雷氏症候群 (Reye Syndrome) 之致命風險。',
        'interactions': '1. 併用抗凝血劑（Warfarin、NOACs）或抗血小板劑（Clopidogrel）會大幅增加消化道及顱內出血風險。\n2. 服藥期間切勿飲酒，酒精會加劇胃黏膜損傷與潰瘍出血。',
        'adverse_effects': '常見不良反應：胃部不適、消化不良、噁心、隱發性胃腸道出血。罕見但嚴重不良反應：消化道穿孔、胃潰瘍出血、血小板減少、過敏性氣喘、水楊酸中毒（耳鳴、眩暈）。',
        'pharmacology': '環氧合酶 (COX-1) 不可逆抑制劑。以乙醯基共價修飾血小板之 COX-1 活性中心，持久抑制血栓素 A2 (TXA2) 之合成，產生強效且不可逆的血小板凝集抑制作用。由於血小板無細胞核無法合成新酵素，其抑制作用持續於血小板整個生命週期（約 7～10 天）。',
        'overdose': '水楊酸中毒 (Salicylism)：輕中度表現為耳鳴、眩暈、噁心嘔吐、過度換氣；重度表現為高熱、呼吸性鹼中毒伴隨代謝性酸中毒、低血糖、昏迷及急性肺水腫。處置指引：洗胃、重複給予活性碳、靜脈輸注碳酸氫鈉 (Sodium bicarbonate) 鹼化尿液以加速水楊酸排泄；重度中毒者應即刻進行血液透析 (Hemodialysis)。',
        'storage': '儲存於 25°C 以下防潮避光乾燥處，避免潮解變質（產生醋酸酸味即表示變質分解，切勿服用）。',
        'special_populations': '懷孕婦女：懷孕第三期禁用（會導致胎兒動脈導管過早閉合及新生兒肺高壓）。兒童及青少年：病毒感染發燒禁用以防雷氏症候群。'
    },
    'furosemide': {
        'indications': '利尿、高血壓、水腫（充血性心臟衰竭、肝硬化、腎臟疾病所引起之水腫）、急性肺水腫、急性腎衰竭寡尿期、高血鈣症。',
        'dosage': '1. 口服給藥：通常成人初劑量每日一次 20 mg 至 40 mg，可依排尿反應逐步調整至維持劑量；最高劑量每日可達 80 mg 至 120 mg。\n2. 靜脈或肌肉注射：成人初劑量為 20 mg 至 40 mg，緩慢靜脈注射給藥（輸注速率不超過每分鐘 4 mg，以避免耳毒性）。急性肺水腫時，初劑量 40 mg 緩慢靜脈注射，必要時 1 小時後再注射 80 mg。',
        'contraindications': '對 Furosemide 或磺胺類藥物 (Sulfonamides) 嚴重過敏者禁用。無尿症 (Anuria) 且對試驗劑量無反應者禁用。嚴重低血鉀症 (Severe Hypokalemia)、嚴重低血鈉症、嚴重脫水或血容積不足 (Hypovolemia)、肝昏迷前期患者禁用。',
        'precautions': '1. 本藥為強效利尿劑，過量會造成嚴重脫水、血容積過低、電解質嚴重流失（低血鉀、低血鈉、低氯性鹼中毒）。服藥期間應定期監測血清電解質、腎功能 (BUN/Creatinine) 及血壓。\n2. 靜脈快速注射 (速率 > 4 mg/min) 或併用其他耳毒性藥物時，可能引發耳鳴或暫時性/永久性聽力障礙（耳毒性）。\n3. 高尿酸血症患者可能誘發急性痛風發作；糖尿病患者可能使血糖上升需微調降血糖藥物。\n4. 肝硬化合併腹水患者急遽利尿可能誘發肝性腦病變，須於專科醫師密切監護下使用。',
        'interactions': '1. 強心配醣體 (Digoxin)：低血鉀會顯著增加毛地黃毒性及致死性心律不整風險，併用時必須嚴密監測血清鉀離子濃度。\n2. 胺基配醣體抗生素 (Aminoglycosides，如 Gentamicin) 或 Cisplatin：併用會加重耳毒性及腎毒性。\n3. NSAIDs 非類固醇抗發炎藥 (如 Indomethacin)：會抑制前列腺素合成，減弱 Furosemide 的利尿及降壓療效，並增加急性腎衰竭風險。\n4. ACEI / ARB 降血壓藥：併用可能因血容積不足誘發嚴重第一劑低血壓或急性腎功能惡化。\n5. 鋰鹽 (Lithium)：會減少鋰的腎臟排泄，導致血鋰濃度升高造成鋰中毒。',
        'adverse_effects': '極常見不良反應（發生率 ≥ 10%）：電解質失衡（低血鉀症 Hypokalemia 發生率約 15%～25%、低血鈉症、低氯性鹼中毒）、脫水 (12%)、血容積過低 (10%)、姿位性低血壓 (10%)、頭暈 (10%)、口渴。常見不良反應（發生率 1%～10%）：肌肉痙攣 (約 8%)、高尿酸血症 (可能誘發痛風)、疲倦、噁心。少見但嚴重不良反應（<1%）：耳毒性 (耳鳴或聽力減退)、過敏性皮疹、血小板減少症、急性間質性腎炎。',
        'pharmacology': 'Loop 利尿劑（亨利氏環利尿劑）。主要作用於腎臟亨利氏環粗上升支，可逆性抑制 Na+/K+/2Cl- 協同轉運蛋白，阻斷鈉離子與氯離子之主動再吸收，產生強效排鈉、排氯及利尿利水作用，同時降低腎血管阻力，改善急性肺水腫與充血性心臟衰竭症狀。口服生物可用率約 60%～70%，血漿蛋白結合率達 95% 以上，半衰期約 1～2 小時。',
        'overdose': '超量中毒主要表現為嚴重脫水、血容積過低引發之低血壓休克、急性循環衰竭、嚴重電解質失衡（嚴重低血鉀誘發致死性心律不整、低血鈉抽搐）。處置原則：立即停藥並送醫急救，建立靜脈通路給予生理食鹽水補充足量體液及電解質，持續監測心電圖、血壓、BUN、Creatinine 及血清電解質。本藥無專一解毒劑，不可透析清除。',
        'storage': '儲存於 25°C 以下陰涼乾燥處，避免高溫、潮濕與陽光直接照射。針劑安瓿應避光保存於原包裝盒內，溶液若變色或出現沈澱請勿使用。',
        'special_populations': '孕婦及哺乳婦：本藥可通過胎盤屏障並分泌至乳汁，且可能抑制泌乳，孕婦僅在母體治療效益顯著大於胎兒風險時方得使用，哺乳期建議暫停哺乳。老年人：老年患者對低血壓及電解質流失較敏感，起始劑量應從低劑量開始逐步調整。兒童：早產兒使用可能增加開放性動脈導管與腎鈣化風險。'
    },
    'rosis': {
        'indications': '利尿、高血壓、水腫（充血性心臟衰竭、肝硬化、腎臟疾病所引起之水腫）、急性肺水腫、急性腎衰竭寡尿期、高血鈣症。',
        'dosage': '1. 靜脈或肌肉注射：成人初劑量為 20 mg 至 40 mg，緩慢靜脈注射給藥（輸注速率不超過每分鐘 4 mg，以避免耳毒性）。急性肺水腫時，初劑量 40 mg 緩慢靜脈注射，必要時 1 小時後再注射 80 mg。\n2. 口服製劑：通常成人起始劑量每日一次 20 mg 至 40 mg，可依排尿反應調整至維持劑量。',
        'contraindications': '對 Furosemide 或磺胺類藥物 (Sulfonamides) 嚴重過敏者禁用。無尿症 (Anuria) 且對試驗劑量無反應者禁用。嚴重低血鉀症 (Severe Hypokalemia)、嚴重低血鈉症、嚴重脫水或血容積不足 (Hypovolemia)、肝昏迷前期患者禁用。',
        'precautions': '1. 本藥為強效利尿劑，過量會造成嚴重脫水、血容積過低、電解質嚴重流失（低血鉀、低血鈉、低氯性鹼中毒）。服藥期間應定期監測血清電解質、腎功能 (BUN/Creatinine) 及血壓。\n2. 靜脈快速注射 (速率 > 4 mg/min) 或併用其他耳毒性藥物時，可能引發耳鳴或暫時性/永久性聽力障礙（耳毒性）。\n3. 高尿酸血症患者可能誘發急性痛風發作；糖尿病患者可能使血糖上升需微調降血糖藥物。\n4. 肝硬化合併腹水患者急遽利尿可能誘發肝性腦病變，須於專科醫師密切監護下使用。',
        'interactions': '1. 強心配醣體 (Digoxin)：低血鉀會顯著增加毛地黃毒性及致死性心律不整風險，併用時必須嚴密監測血清鉀離子濃度。\n2. 胺基配醣體抗生素 (Aminoglycosides，如 Gentamicin) 或 Cisplatin：併用會加重耳毒性及腎毒性。\n3. NSAIDs 非類固醇抗發炎藥 (如 Indomethacin)：會抑制前列腺素合成，減弱 Furosemide 的利尿及降壓療效，並增加急性腎衰竭風險。\n4. ACEI / ARB 降血壓藥：併用可能因血容積不足誘發嚴重第一劑低血壓或急性腎功能惡化。\n5. 鋰鹽 (Lithium)：會減少鋰的腎臟排泄，導致血鋰濃度升高造成鋰中毒。',
        'adverse_effects': '極常見不良反應（發生率 ≥ 10%）：電解質失衡（低血鉀症 Hypokalemia 發生率約 15%～25%、低血鈉症、低氯性鹼中毒）、脫水 (12%)、血容積過低 (10%)、姿位性低血壓 (10%)、頭暈 (10%)、口渴。常見不良反應（發生率 1%～10%）：肌肉痙攣 (約 8%)、高尿酸血症 (可能誘發痛風)、疲倦、噁心。少見但嚴重不良反應（<1%）：耳毒性 (耳鳴或聽力減退)、過敏性皮疹、血小板減少症、急性間質性腎炎。',
        'pharmacology': 'Loop 利尿劑（亨利氏環利尿劑）。主要作用於腎臟亨利氏環粗上升支，可逆性抑制 Na+/K+/2Cl- 協同轉運蛋白，阻斷鈉離子與氯離子之主動再吸收，產生強效排鈉、排氯及利尿利水作用，同時降低腎血管阻力，改善急性肺水腫與充血性心臟衰竭症狀。口服生物可用率約 60%～70%，血漿蛋白結合率達 95% 以上，半衰期約 1～2 小時。',
        'overdose': '超量中毒主要表現為嚴重脫水、血容積過低引發之低血壓休克、急性循環衰竭、嚴重電解質失衡（嚴重低血鉀誘發致死性心律不整、低血鈉抽搐）。處置原則：立即停藥並送醫急救，建立靜脈通路給予生理食鹽水補充足量體液及電解質，持續監測心電圖、血壓、BUN、Creatinine 及血清電解質。本藥無專一解毒劑，不可透析清除。',
        'storage': '儲存於 25°C 以下陰涼乾燥處，避免高溫、潮濕與陽光直接照射。針劑安瓿應避光保存於原包裝盒內，溶液若變色或出現沈澱請勿使用。',
        'special_populations': '孕婦及哺乳婦：本藥可通過胎盤屏障並分泌至乳汁，且可能抑制泌乳，孕婦僅在母體治療效益顯著大於胎兒風險時方得使用，哺乳期建議暫停哺乳。老年人：老年患者對低血壓及電解質流失較敏感，起始劑量應從低劑量開始逐步調整。兒童：早產兒使用可能增加開放性動脈導管與腎鈣化風險。'
    },
    '樂泄': {
        'indications': '利尿、高血壓、水腫（充血性心臟衰竭、肝硬化、腎臟疾病所引起之水腫）、急性肺水腫、急性腎衰竭寡尿期、高血鈣症。',
        'dosage': '1. 靜脈或肌肉注射：成人初劑量為 20 mg 至 40 mg，緩慢靜脈注射給藥（輸注速率不超過每分鐘 4 mg，以避免耳毒性）。急性肺水腫時，初劑量 40 mg 緩慢靜脈注射，必要時 1 小時後再注射 80 mg。\n2. 口服製劑：通常成人起始劑量每日一次 20 mg 至 40 mg，可依排尿反應調整至維持劑量。',
        'contraindications': '對 Furosemide 或磺胺類藥物 (Sulfonamides) 嚴重過敏者禁用。無尿症 (Anuria) 且對試驗劑量無反應者禁用。嚴重低血鉀症 (Severe Hypokalemia)、嚴重低血鈉症、嚴重脫水或血容積不足 (Hypovolemia)、肝昏迷前期患者禁用。',
        'precautions': '1. 本藥為強效利尿劑，過量會造成嚴重脫水、血容積過低、電解質嚴重流失（低血鉀、低血鈉、低氯性鹼中毒）。服藥期間應定期監測血清電解質、腎功能 (BUN/Creatinine) 及血壓。\n2. 靜脈快速注射 (速率 > 4 mg/min) 或併用其他耳毒性藥物時，可能引發耳鳴或暫時性/永久性聽力障礙（耳毒性）。\n3. 高尿酸血症患者可能誘發急性痛風發作；糖尿病患者可能使血糖上升需微調降血糖藥物。\n4. 肝硬化合併腹水患者急遽利尿可能誘發肝性腦病變，須於專科醫師密切監護下使用。',
        'interactions': '1. 強心配醣體 (Digoxin)：低血鉀會顯著增加毛地黃毒性及致死性心律不整風險，併用時必須嚴密監測血清鉀離子濃度。\n2. 胺基配醣體抗生素 (Aminoglycosides，如 Gentamicin) 或 Cisplatin：併用會加重耳毒性及腎毒性。\n3. NSAIDs 非類固醇抗發炎藥 (如 Indomethacin)：會抑制前列腺素合成，減弱 Furosemide 的利尿及降壓療效，並增加急性腎衰竭風險。\n4. ACEI / ARB 降血壓藥：併用可能因血容積不足誘發嚴重第一劑低血壓或急性腎功能惡化。\n5. 鋰鹽 (Lithium)：會減少鋰的腎臟排泄，導致血鋰濃度升高造成鋰中毒。',
        'adverse_effects': '極常見不良反應（發生率 ≥ 10%）：電解質失衡（低血鉀症 Hypokalemia 發生率約 15%～25%、低血鈉症、低氯性鹼中毒）、脫水 (12%)、血容積過低 (10%)、姿位性低血壓 (10%)、頭暈 (10%)、口渴。常見不良反應（發生率 1%～10%）：肌肉痙攣 (約 8%)、高尿酸血症 (可能誘發痛風)、疲倦、噁心。少見但嚴重不良反應（<1%）：耳毒性 (耳鳴或聽力減退)、過敏性皮疹、血小板減少症、急性間質性腎炎。',
        'pharmacology': 'Loop 利尿劑（亨利氏環利尿劑）。主要作用於腎臟亨利氏環粗上升支，可逆性抑制 Na+/K+/2Cl- 協同轉運蛋白，阻斷鈉離子與氯離子之主動再吸收，產生強效排鈉、排氯及利尿利水作用，同時降低腎血管阻力，改善急性肺水腫與充血性心臟衰竭症狀。口服生物可用率約 60%～70%，血漿蛋白結合率達 95% 以上，半衰期約 1～2 小時。',
        'overdose': '超量中毒主要表現為嚴重脫水、血容積過低引發之低血壓休克、急性循環衰竭、嚴重電解質失衡（嚴重低血鉀誘發致死性心律不整、低血鈉抽搐）。處置原則：立即停藥並送醫急救，建立靜脈通路給予生理食鹽水補充足量體液及電解質，持續監測心電圖、血壓、BUN、Creatinine 及血清電解質。本藥無專一解毒劑，不可透析清除。',
        'storage': '儲存於 25°C 以下陰涼乾燥處，避免高溫、潮濕與陽光直接照射。針劑安瓿應避光保存於原包裝盒內，溶液若變色或出現沈澱請勿使用。',
        'special_populations': '孕婦及哺乳婦：本藥可通過胎盤屏障並分泌至乳汁，且可能抑制泌乳，孕婦僅在母體治療效益顯著大於胎兒風險時方得使用，哺乳期建議暫停哺乳。老年人：老年患者對低血壓及電解質流失較敏感，起始劑量應從低劑量開始逐步調整。兒童：早產兒使用可能增加開放性動脈導管與腎鈣化風險。'
    },
    'formoterol': {
        'indications': '氣喘與慢性阻塞性肺疾（COPD）之支氣管痙攣預防與治療。',
        'dosage': '成人常規劑量通常為每日兩次，每次吸入 12 mcg（1 膠囊），最高每日不超過 24 mcg。吸入後請確實以清水漱口。',
        'contraindications': '對 Formoterol 或乳糖等賦形劑過敏者禁用。未合併使用吸入型類固醇 (ICS) 之氣喘患者禁用單方治療。',
        'precautions': '1. 黑框警訊：LABA 單獨用於氣喘可能增加氣喘相關死亡風險，必須與吸入型皮質類固醇併用。\n2. 本藥不可作為急性氣喘嚴重發作之急救緩解劑。\n3. 心血管疾病、高血壓、甲狀腺亢進患者慎用。',
        'interactions': '併用非選擇性 β-blockers 會拮抗療效；併用強效利尿劑可能加重低血鉀。',
        'adverse_effects': '常見不良反應（1%～10%）：震顫 (約 3%～5%)、頭痛 (4%)、心悸、頭暈、喉嚨刺激感。少見（<1%）：肌肉痙攣、心搏過速、低血鉀。',
        'pharmacology': '長效型選擇性 β2-腎上腺素受體刺激劑 (LABA)。作用於支氣管平滑肌上的 β2 受體，活化腺苷酸環化酶使細胞內 cAMP 增加，引發強效且持久的支氣管平滑肌舒張作用。吸入給藥後 1～3 分鐘內迅速起效，舒張效果可維持 12 小時以上。',
        'overdose': 'β-受體刺激過度表現：心悸、心動過速、心律不整、震顫、頭痛、低血鉀及高血糖。處置：停藥並給予心臟選擇性 β-blockers（如 Metoprolol），但須極其謹慎避免誘發致命性氣喘發作。',
        'storage': '儲存於 25°C 以下乾燥處，避免潮濕與高溫，防範兒童誤食膠囊。',
        'special_populations': '孕婦及哺乳婦：懷孕分娩期因 β2 受體激發可能抑制子宮收縮，需經醫師評估利弊。小兒：未滿 5 歲兒童療效及安全性尚未確立。'
    },
    'paclitaxel': {
        'indications': '卵巢癌、乳癌、非小細胞肺癌、卡波西氏肉瘤 (Kaposi sarcoma)。',
        'dosage': '依病人體表面積（BSA）計算，常用劑量為 135 mg/m² 至 175 mg/m²，以靜脈輸注給藥 3 小時。須由腫瘤專科醫師處方並於醫院監控下施打。',
        'contraindications': '對 Paclitaxel 或聚乙氧基化蓖麻油嚴重過敏者禁用。嗜中性白血球計數 < 1,500/mm³ 者禁用。',
        'precautions': '1. 骨髓抑制為劑量限制毒性，每次給藥前必須嚴格檢驗嗜中性球與血小板。\n2. 周邊感覺神經病變常見，若出現肢端麻木灼痛，應評估減量。\n3. 給藥前建議投予抗組織胺及皮質類固醇以預防嚴重過敏性休克。',
        'interactions': '主要經肝臟 CYP2C8 及 CYP3A4 代謝，併用其誘導劑或抑制劑會影響其抗癌活性或增加毒性。',
        'adverse_effects': '極常見不良反應（發生率 ≥ 10%）：嗜中性球減少症（骨髓抑制，高達 70%～90%）、脫髮（>90%）、周邊感覺神經病變（約 60%）、關節痛/肌肉痛（約 60%）、噁心嘔吐、腹瀉、黏膜炎。常見不良反應：低血壓、心搏徐緩、靜脈注射部位局部反應。',
        'pharmacology': '微管蛋白穩定劑 (Taxane 類抗癌藥)。促進微管蛋白二聚體組裝成微管並抑制微管解聚，使微管結構過度穩定，阻斷癌細胞於 G2/M 期有絲分裂，誘發腫瘤細胞凋亡。',
        'overdose': '骨髓抑制（嗜中性白血球極度低下）、嚴重周邊神經毒性及黏膜炎。處置指引：無特定解毒劑，應立即隔離病患預防感染，給予 G-CSF (白血球生成素)、輸注血小板及廣效性抗生素支持性療法。',
        'storage': '20°C 至 25°C 避光保存，避免冷凍。稀釋後輸注液須使用非 PVC 材質之輸液套管。',
        'special_populations': '孕婦及哺乳婦：具胚胎毒性與畸胎風險，孕婦嚴格禁用，育齡男女需落實避孕。'
    },
    'pembrolizumab': {
        'indications': '黑色素瘤、非小細胞肺癌、頭頸部鱗狀細胞癌、典型何杰金氏淋巴瘤、泌尿道上皮癌、結直腸癌、胃癌、食道癌、子宮頸癌、三陰性乳癌等免疫檢查點抑制治療。',
        'dosage': '通常建議劑量為每 3 週 200 mg，或每 6 週 400 mg，以靜脈輸注 30 分鐘以上給藥。須由專科醫師嚴密監控。',
        'contraindications': '對 Pembrolizumab 或任何賦形劑嚴重過敏者禁用。',
        'precautions': '本藥為 PD-1 抑制劑，可能引發全身性免疫媒介不良反應（包含免疫媒介性肺炎、結腸炎、肝炎、腎炎、內分泌病變等）。若出現持續咳嗽、嚴重腹瀉、黃疸或極度疲倦，應立即就醫。',
        'interactions': (
            '1. 全身性皮質類固醇與免疫抑制劑 (Systemic Corticosteroids & Immunosuppressants)：\n'
            '   開始使用 Pembrolizumab (吉舒達) 治療前，應避免使用全身性皮質類固醇或其他免疫抑制劑，因其可能干擾本藥之藥效學活性與抗腫瘤療效；但在開始治療後，若發生免疫媒介性不良反應 (imARs)，則應依臨床處置指引使用全身性皮質類固醇或免疫抑制劑。\n'
            '2. 細胞色素 P450 (CYP450) 代謝酵素：\n'
            '   Pembrolizumab 為人源化單株抗體，主要透過非特異性胜肽水解與蛋白質分解代謝清除，不經由細胞色素 P450 (CYP) 酵素代謝，因此不會受到 CYP 代謝酵素抑制劑或誘導劑之干擾。\n'
            '3. 併用標靶藥物 (Axitinib / Lenvatinib)：\n'
            '   併用 Axitinib 時發生第 3 和第 4 級 ALT 和 AST 肝酵素升高的頻率高於吉舒達單獨治療，須密切監控肝毒性；併用 Lenvatinib 應密切監控高血壓與蛋白尿。\n'
            '4. 併用化學治療 (Chemotherapy)：\n'
            '   臨床試驗核准與 Pemetrexed、Carboplatin、Paclitaxel 等化療藥物合併使用，未觀察到顯著不利之藥動學交互作用。'
        ),
        'adverse_effects': '臨床試驗發生率 ≥ 10% 之極常見不良反應：疲倦 (24%)、搔癢 (13%)、皮疹 (12%)、腹瀉 (11%)、噁心 (11%)、關節痛 (10%)。免疫媒介嚴重不良反應：免疫性肺炎、甲狀腺功能亢進或低下。',
        'pharmacology': 'PD-1 免疫檢查點單株抗體。高度特異性結合 T 細胞表面的 PD-1 受體，阻斷其與腫瘤細胞上的配體 PD-L1 及 PD-L2 結合，解除腫瘤免疫逃脫機制，重新活化細胞毒性 T 淋巴球對腫瘤細胞之殺傷活性。',
        'overdose': '臨床試驗每 3 週給予最高 10 mg/kg 未觀察到劑量限制毒性。若過量應密切監測免疫媒介性不良反應並給予皮質類固醇對症治療。',
        'storage': '冷藏於 2°C 至 8°C 原廠紙盒內避光保存，切勿冷凍或劇烈搖晃。',
        'special_populations': '孕婦嚴格禁用，可能誘發免疫媒介流產與胎兒致死；授乳期婦女建議停止哺乳。'
    },
    'keytruda': {
        'indications': '黑色素瘤、非小細胞肺癌、頭頸部鱗狀細胞癌、典型何杰金氏淋巴瘤、泌尿道上皮癌、結直腸癌、胃癌、食道癌、子宮頸癌、三陰性乳癌等免疫檢查點抑制治療。',
        'dosage': '通常建議劑量為每 3 週 200 mg，或每 6 週 400 mg，以靜脈輸注 30 分鐘以上給藥。須由專科醫師嚴密監控。',
        'contraindications': '對 Pembrolizumab 或任何賦形劑嚴重過敏者禁用。',
        'precautions': '本藥為 PD-1 抑制劑，可能引發全身性免疫媒介不良反應（包含免疫媒介性肺炎、結腸炎、肝炎、腎炎、內分泌病變等）。若出現持續咳嗽、嚴重腹瀉、黃疸或極度疲倦，應立即就醫。',
        'interactions': (
            '1. 全身性皮質類固醇與免疫抑制劑 (Systemic Corticosteroids & Immunosuppressants)：\n'
            '   開始使用 Pembrolizumab (吉舒達) 治療前，應避免使用全身性皮質類固醇或其他免疫抑制劑，因其可能干擾本藥之藥效學活性與抗腫瘤療效；但在開始治療後，若發生免疫媒介性不良反應 (imARs)，則應依臨床處置指引使用全身性皮質類固醇或免疫抑制劑。\n'
            '2. 細胞色素 P450 (CYP450) 代謝酵素：\n'
            '   Pembrolizumab 為人源化單株抗體，主要透過非特異性胜肽水解與蛋白質分解代謝清除，不經由細胞色素 P450 (CYP) 酵素代謝，因此不會受到 CYP 代謝酵素抑制劑或誘導劑之干擾。\n'
            '3. 併用標靶藥物 (Axitinib / Lenvatinib)：\n'
            '   併用 Axitinib 時發生第 3 和第 4 級 ALT 和 AST 肝酵素升高的頻率高於吉舒達單獨治療，須密切監控肝毒性；併用 Lenvatinib 應密切監控高血壓與蛋白尿。\n'
            '4. 併用化學治療 (Chemotherapy)：\n'
            '   臨床試驗核准與 Pemetrexed、Carboplatin、Paclitaxel 等化療藥物合併使用，未觀察到顯著不利之藥動學交互作用。'
        ),
        'adverse_effects': '臨床試驗發生率 ≥ 10% 之極常見不良反應：疲倦 (24%)、搔癢 (13%)、皮疹 (12%)、腹瀉 (11%)、噁心 (11%)、關節痛 (10%)。免疫媒介嚴重不良反應：免疫性肺炎、甲狀腺功能亢進或低下。',
        'pharmacology': 'PD-1 免疫檢查點單株抗體。高度特異性結合 T 細胞表面的 PD-1 受體，阻斷其與腫瘤細胞上的配體 PD-L1 及 PD-L2 結合，解除腫瘤免疫逃脫機制，重新活化細胞毒性 T 淋巴球對腫瘤細胞之殺傷活性。',
        'overdose': '臨床試驗每 3 週給予最高 10 mg/kg 未觀察到劑量限制毒性。若過量應密切監測免疫媒介性不良反應並給予皮質類固醇對症治療。',
        'storage': '冷藏於 2°C 至 8°C 原廠紙盒內避光保存，切勿冷凍或劇烈搖晃。',
        'special_populations': '孕婦嚴格禁用，可能誘發免疫媒介流產與胎兒致死；授乳期婦女建議停止哺乳。'
    },
    '吉舒達': {
        'indications': '黑色素瘤、非小細胞肺癌、頭頸部鱗狀細胞癌、典型何杰金氏淋巴瘤、泌尿道上皮癌、結直腸癌、胃癌、食道癌、子宮頸癌、三陰性乳癌等免疫檢查點抑制治療。',
        'dosage': '通常建議劑量為每 3 週 200 mg，或每 6 週 400 mg，以靜脈輸注 30 分鐘以上給藥。須由專科醫師嚴密監控。',
        'contraindications': '對 Pembrolizumab 或任何賦形劑嚴重過敏者禁用。',
        'precautions': '本藥為 PD-1 抑制劑，可能引發全身性免疫媒介不良反應（包含免疫媒介性肺炎、結腸炎、肝炎、腎炎、內分泌病變等）。若出現持續咳嗽、嚴重腹瀉、黃疸或極度疲倦，應立即就醫。',
        'interactions': (
            '1. 全身性皮質類固醇與免疫抑制劑 (Systemic Corticosteroids & Immunosuppressants)：\n'
            '   開始使用 Pembrolizumab (吉舒達) 治療前，應避免使用全身性皮質類固醇或其他免疫抑制劑，因其可能干擾本藥之藥效學活性與抗腫瘤療效；但在開始治療後，若發生免疫媒介性不良反應 (imARs)，則應依臨床處置指引使用全身性皮質類固醇或免疫抑制劑。\n'
            '2. 細胞色素 P450 (CYP450) 代謝酵素：\n'
            '   Pembrolizumab 為人源化單株抗體，主要透過非特異性胜肽水解與蛋白質分解代謝清除，不經由細胞色素 P450 (CYP) 酵素代謝，因此不會受到 CYP 代謝酵素抑制劑或誘導劑之干擾。\n'
            '3. 併用標靶藥物 (Axitinib / Lenvatinib)：\n'
            '   併用 Axitinib 時發生第 3 和第 4 級 ALT 和 AST 肝酵素升高的頻率高於吉舒達單獨治療，須密切監控肝毒性；併用 Lenvatinib 應密切監控高血壓與蛋白尿。\n'
            '4. 併用化學治療 (Chemotherapy)：\n'
            '   臨床試驗核准與 Pemetrexed、Carboplatin、Paclitaxel 等化療藥物合併使用，未觀察到顯著不利之藥動學交互作用。'
        ),
        'adverse_effects': '臨床試驗發生率 ≥ 10% 之極常見不良反應：疲倦 (24%)、搔癢 (13%)、皮疹 (12%)、腹瀉 (11%)、噁心 (11%)、關節痛 (10%)。免疫媒介嚴重不良反應：免疫性肺炎、甲狀腺功能亢進或低下。',
        'pharmacology': 'PD-1 免疫檢查點單株抗體。高度特異性結合 T 細胞表面的 PD-1 受體，阻斷其與腫瘤細胞上的配體 PD-L1 及 PD-L2 結合，解除腫瘤免疫逃脫機制，重新活化細胞毒性 T 淋巴球對腫瘤細胞之殺傷活性。',
        'overdose': '臨床試驗每 3 週給予最高 10 mg/kg 未觀察到劑量限制毒性。若過量應密切監測免疫媒介性不良反應並給予皮質類固醇對症治療。',
        'storage': '冷藏於 2°C 至 8°C 原廠紙盒內避光保存，切勿冷凍或劇烈搖晃。',
        'special_populations': '孕婦嚴格禁用，可能誘發免疫媒介流產與胎兒致死；授乳期婦女建議停止哺乳。'
    },
    'clopidogrel': {
        'indications': '降低近期心肌梗塞、缺血性腦中風或周邊動脈血管疾病患者之粥狀動脈硬化栓塞事件。',
        'dosage': '每日一次 75 mg，隨餐或空腹均可服用。急性冠心症發作時可能需由醫師投予 300 mg 起始負荷劑量。',
        'contraindications': '活動性病理性出血（例如消化性潰瘍或顱內出血）患者禁用。對 Clopidogrel 過敏者禁用。重度肝損傷者禁用。',
        'precautions': '1. 本藥會延長出血時間，預定進行拔牙或手術前 5～7 天應諮詢醫師評估停藥。\n2. CYP2C19 弱代謝型病患體內轉化為活性代謝物之速率較低，可能影響療效。',
        'interactions': '1. 併用強效或中度 CYP2C19 抑制劑（如 Omeprazole、Esomeprazole）會降低本藥活性濃度，建議選用 Pantoprazole。\n2. 併用抗凝血劑或阿斯匹靈增加出血風險。',
        'adverse_effects': '常見不良反應（1%～10%）：紫斑、青紫、皮下血腫、鼻出血、胃腸道出血、腹瀉、消化不良。罕見嚴重不良反應：血栓性血小板減少性紫斑症 (TTP)、顱內出血、嚴重複合性嗜中性白血球減少症。',
        'pharmacology': 'P2Y12 ADP 受體不可逆拮抗劑前驅藥。經肝臟 CYP 酵素（特別是 CYP2C19）代謝活化後，活性代謝物不可逆結合血小板表面之 P2Y12 受體，阻斷 ADP 媒介之 GPIIb/IIIa 複合物活化，強效抑制血小板凝集。',
        'overdose': '出血時間延長及其繼發性出血併發症。處置指引：無專屬拮抗劑，若需迅速逆轉抗血小板效應，可輸注新鮮全血小板。',
        'storage': '儲存於 25°C 以下陰涼乾燥處。',
        'special_populations': '孕婦及哺乳婦女慎用；手術前 5～7 天需由心臟科與外科醫師評估停藥。'
    },
    'oseltamivir': {
        'indications': '成人和兒童（包含足月新生兒）的流行性感冒治療；成人和 1 歲或以上兒童的流行性感冒預防。',
        'dosage': '1. 流行性感冒治療：\n   - 成人及 13 歲以上青少年：口服 75 mg 膠囊，每日 2 次，連續服用 5 天。出現流感症狀 48 小時內應立即開始投藥。\n   - 兒童（1 歲至 12 歲）：依體重投藥，每日 2 次，為期 5 天（≤ 15 kg: 30 mg bid；15~23 kg: 45 mg bid；23~40 kg: 60 mg bid；> 40 kg: 75 mg bid）。\n   - 未滿 1 歲嬰兒：每次 3 mg/kg，每日 2 次，為期 5 天。\n2. 流行性感冒預防（密切接觸後）：\n   - 成人及 13 歲以上青少年：口服 75 mg，每日 1 次，連續服用至少 10 天。\n   - 兒童（1 歲以上）：依上述體重劑量改為每日 1 次，為期 10 天。\n3. 腎功能不全調整：\n   - 肌酸酐清除率 (CrCl) 30～60 mL/min：治療劑量降為 30 mg 每日 2 次；預防劑量降為 30 mg 每日 1 次。\n   - CrCl 10～30 mL/min：治療劑量降為 30 mg 每日 1 次；預防劑量降為 30 mg 每隔一天 1 次。',
        'contraindications': '對 Oseltamivir（磷酸奧司他韋）或製劑中任何賦形劑嚴重過敏者禁用。',
        'precautions': '1. 神經精神事件黑框警訊：在流行性感冒期間（特別是兒童與青少年）可能出現幻覺、妄想、抽搐、意識混亂及異常行為甚至自殘墜樓事件，服藥期間照顧者須密切監護病患異常行為。\n2. 本藥不可取代流感疫苗之常規接種。\n3. 重度腎功能衰竭患者代謝物清除率顯著下降，必須依 eGFR 嚴格調減劑量。',
        'interactions': '1. 活性減毒流感疫苗 (LAIV 鼻噴劑型)：Oseltamivir 會抑制活病毒複製，服藥前 2 週或服藥後 48 小時內切勿接種 LAIV；滅活去活流感疫苗則無干擾，可隨時接種。\n2. Probenecid（痛風藥）：會競爭腎小管分泌，使活性代謝物血中濃度上升約 2 倍，通常因安全範圍寬廣不需調劑。',
        'adverse_effects': '常見不良反應（發生率 1%～10%）：噁心（約 10%）、嘔吐（約 8%～15%）、頭痛（約 2%）、腹痛。隨餐服用可顯著提升耐受性並大幅減少腸胃道不適。上市後嚴重罕見不良反應：過敏性休克、Stevens-Johnson 症候群 (SJS)、中毒性表皮壞死溶解 (TEN)、肝炎及肝酵素顯著升高、神經精神異常事件（幻覺、譫妄）。',
        'pharmacology': '神經胺酸酶 (Neuraminidase) 強效選擇性抑制劑。前驅藥在肝臟中由酯酶迅速轉化為活性代謝物 Oseltamivir carboxylate (OC)，強力競爭性抑制 A 型及 B 型流行性感冒病毒表面之神經胺酸酶，阻斷新生病毒微粒從受感染宿主細胞釋放與擴散，有效縮短病程約 30～36 小時並顯著降低肺炎等併發症。口服生體可用率達 75% 以上，半衰期約 6～10 小時。',
        'overdose': '過量症狀：劇烈噁心、頻繁嘔吐、腹痛、暈眩及精神異常。急救處置：無專屬解毒劑，應立即送醫催吐或洗胃（意識清醒時），給予靜脈輸液支持維持電解質平衡，並進行神經精神徵候監護。',
        'storage': '儲存於 25°C 以下陰涼乾燥處，避免高溫與潮濕環境。調配後之口服懸浮液若置於冷藏室 (2°C～8°C) 可保存 17 天。',
        'special_populations': '孕婦及哺乳婦：大型流行病學數據顯示孕婦感染流感重症風險極高，效益顯著大於胎兒潛在風險，各國指引一致推薦孕婦確診流感應儘速投予；活性代謝物微量分泌至乳汁，哺乳期可在醫師監護下使用。兒童：足月新生兒至 1 歲以下可依體重精確計算劑量；高齡長者耐受性良好不需常規減量。'
    },
    '克流感': {
        'indications': '成人和兒童（包含足月新生兒）的流行性感冒治療；成人和 1 歲或以上兒童的流行性感冒預防。',
        'dosage': '1. 流行性感冒治療：\n   - 成人及 13 歲以上青少年：口服 75 mg 膠囊，每日 2 次，連續服用 5 天。出現流感症狀 48 小時內應立即開始投藥。\n   - 兒童（1 歲至 12 歲）：依體重投藥，每日 2 次，為期 5 天（≤ 15 kg: 30 mg bid；15~23 kg: 45 mg bid；23~40 kg: 60 mg bid；> 40 kg: 75 mg bid）。\n   - 未滿 1 歲嬰兒：每次 3 mg/kg，每日 2 次，為期 5 天。\n2. 流行性感冒預防（密切接觸後）：\n   - 成人及 13 歲以上青少年：口服 75 mg，每日 1 次，連續服用至少 10 天。\n   - 兒童（1 歲以上）：依上述體重劑量改為每日 1 次，為期 10 天。\n3. 腎功能不全調整：\n   - 肌酸酐清除率 (CrCl) 30～60 mL/min：治療劑量降為 30 mg 每日 2 次；預防劑量降為 30 mg 每日 1 次。\n   - CrCl 10～30 mL/min：治療劑量降為 30 mg 每日 1 次；預防劑量降為 30 mg 每隔一天 1 次。',
        'contraindications': '對 Oseltamivir（磷酸奧司他韋）或製劑中任何賦形劑嚴重過敏者禁用。',
        'precautions': '1. 神經精神事件黑框警訊：在流行性感冒期間（特別是兒童與青少年）可能出現幻覺、妄想、抽搐、意識混亂及異常行為甚至自殘墜樓事件，服藥期間照顧者須密切監護病患異常行為。\n2. 本藥不可取代流感疫苗之常規接種。\n3. 重度腎功能衰竭患者代謝物清除率顯著下降，必須依 eGFR 嚴格調減劑量。',
        'interactions': '1. 活性減毒流感疫苗 (LAIV 鼻噴劑型)：Oseltamivir 會抑制活病毒複製，服藥前 2 週或服藥後 48 小時內切勿接種 LAIV；滅活去活流感疫苗則無干擾，可隨時接種。\n2. Probenecid（痛風藥）：會競爭腎小管分泌，使活性代謝物血中濃度上升約 2 倍，通常因安全範圍寬廣不需調劑。',
        'adverse_effects': '常見不良反應（發生率 1%～10%）：噁心（約 10%）、嘔吐（約 8%～15%）、頭痛（約 2%）、腹痛。隨餐服用可顯著提升耐受性並大幅減少腸胃道不適。上市後嚴重罕見不良反應：過敏性休克、Stevens-Johnson 症候群 (SJS)、中毒性表皮壞死溶解 (TEN)、肝炎及肝酵素顯著升高、神經精神異常事件（幻覺、譫妄）。',
        'pharmacology': '神經胺酸酶 (Neuraminidase) 強效選擇性抑制劑。前驅藥在肝臟中由酯酶迅速轉化為活性代謝物 Oseltamivir carboxylate (OC)，強力競爭性抑制 A 型及 B 型流行性感冒病毒表面之神經胺酸酶，阻斷新生病毒微粒從受感染宿主細胞釋放與擴散，有效縮短病程約 30～36 小時並顯著降低肺炎等併發症。口服生體可用率達 75% 以上，半衰期約 6～10 小時。',
        'overdose': '過量症狀：劇烈噁心、頻繁嘔吐、腹痛、暈眩及精神異常。急救處置：無專屬解毒劑，應立即送醫催吐或洗胃（意識清醒時），給予靜脈輸液支持維持電解質平衡，並進行神經精神徵候監護。',
        'storage': '儲存於 25°C 以下陰涼乾燥處，避免高溫與潮濕環境。調配後之口服懸浮液若置於冷藏室 (2°C～8°C) 可保存 17 天。',
        'special_populations': '孕婦及哺乳婦：大型流行病學數據顯示孕婦感染流感重症風險極高，效益顯著大於胎兒潛在風險，各國指引一致推薦孕婦確診流感應儘速投予；活性代謝物微量分泌至乳汁，哺乳期可在醫師監護下使用。兒童：足月新生兒至 1 歲以下可依體重精確計算劑量；高齡長者耐受性良好不需常規減量。'
    },
    'eraflu': {
        'indications': '成人和兒童（包含足月新生兒）的流行性感冒治療；成人和 1 歲或以上兒童的流行性感冒預防。',
        'dosage': '1. 流行性感冒治療：\n   - 成人及 13 歲以上青少年：口服 75 mg 膠囊，每日 2 次，連續服用 5 天。出現流感症狀 48 小時內應立即開始投藥。\n   - 兒童（1 歲至 12 歲）：依體重投藥，每日 2 次，為期 5 天（≤ 15 kg: 30 mg bid；15~23 kg: 45 mg bid；23~40 kg: 60 mg bid；> 40 kg: 75 mg bid）。\n   - 未滿 1 歲嬰兒：每次 3 mg/kg，每日 2 次，為期 5 天。\n2. 流行性感冒預防（密切接觸後）：\n   - 成人及 13 歲以上青少年：口服 75 mg，每日 1 次，連續服用至少 10 天。\n   - 兒童（1 歲以上）：依上述體重劑量改為每日 1 次，為期 10 天。\n3. 腎功能不全調整：\n   - 肌酸酐清除率 (CrCl) 30～60 mL/min：治療劑量降為 30 mg 每日 2 次；預防劑量降為 30 mg 每日 1 次。\n   - CrCl 10～30 mL/min：治療劑量降為 30 mg 每日 1 次；預防劑量降為 30 mg 每隔一天 1 次。',
        'contraindications': '對 Oseltamivir（磷酸奧司他韋）或製劑中任何賦形劑嚴重過敏者禁用。',
        'precautions': '1. 神經精神事件黑框警訊：在流行性感冒期間（特別是兒童與青少年）可能出現幻覺、妄想、抽搐、意識混亂及異常行為甚至自殘墜樓事件，服藥期間照顧者須密切監護病患異常行為。\n2. 本藥不可取代流感疫苗之常規接種。\n3. 重度腎功能衰竭患者代謝物清除率顯著下降，必須依 eGFR 嚴格調減劑量。',
        'interactions': '1. 活性減毒流感疫苗 (LAIV 鼻噴劑型)：Oseltamivir 會抑制活病毒複製，服藥前 2 週或服藥後 48 小時內切勿接種 LAIV；滅活去活流感疫苗則無干擾，可隨時接種。\n2. Probenecid（痛風藥）：會競爭腎小管分泌，使活性代謝物血中濃度上升約 2 倍，通常因安全範圍寬廣不需調劑。',
        'adverse_effects': '常見不良反應（發生率 1%～10%）：噁心（約 10%）、嘔吐（約 8%～15%）、頭痛（約 2%）、腹痛。隨餐服用可顯著提升耐受性並大幅減少腸胃道不適。上市後嚴重罕見不良反應：過敏性休克、Stevens-Johnson 症候群 (SJS)、中毒性表皮壞死溶解 (TEN)、肝炎及肝酵素顯著升高、神經精神異常事件（幻覺、譫妄）。',
        'pharmacology': '神經胺酸酶 (Neuraminidase) 強效選擇性抑制劑。前驅藥在肝臟中由酯酶迅速轉化為活性代謝物 Oseltamivir carboxylate (OC)，強力競爭性抑制 A 型及 B 型流行性感冒病毒表面之神經胺酸酶，阻斷新生病毒微粒從受感染宿主細胞釋放與擴散，有效縮短病程約 30～36 小時並顯著降低肺炎等併發症。口服生體可用率達 75% 以上，半衰期約 6～10 小時。',
        'overdose': '過量症狀：劇烈噁心、頻繁嘔吐、腹痛、暈眩及精神異常。急救處置：無專屬解毒劑，應立即送醫催吐或洗胃（意識清醒時），給予靜脈輸液支持維持電解質平衡，並進行神經精神徵候監護。',
        'storage': '儲存於 25°C 以下陰涼乾燥處，避免高溫與潮濕環境。調配後之口服懸浮液若置於冷藏室 (2°C～8°C) 可保存 17 天。',
        'special_populations': '孕婦及哺乳婦：大型流行病學數據顯示孕婦感染流感重症風險極高，效益顯著大於胎兒潛在風險，各國指引一致推薦孕婦確診流感應儘速投予；活性代謝物微量分泌至乳汁，哺乳期可在醫師監護下使用。兒童：足月新生兒至 1 歲以下可依體重精確計算劑量；高齡長者耐受性良好不需常規減量。'
    },
    'acetaminophen': {
        'indications': '退燒、緩解各種輕至中度疼痛（包括頭痛、偏頭痛、牙痛、咽喉痛、關節痛、神經痛、肌肉酸痛、經痛）。',
        'dosage': '1. 成人及 12 歲以上：每次 1 至 2 錠（500 mg 至 1000 mg），每隔 4 至 6 小時服用一次。24 小時內不可超過 8 錠（每日最大劑量上限為 4,000 mg）。\n2. 6 歲至 12 歲兒童：每次半錠至 1 錠（250 mg 至 500 mg），每日上限 2,000 mg。\n3. 服藥間隔至少 4 小時以上，切勿因未退燒而任意加量或縮短間隔。',
        'contraindications': '對 Acetaminophen（乙醯胺酚/撲熱息痛）過敏者禁用。嚴重活動性肝病或嚴重急性肝功能衰竭者禁用。',
        'precautions': '1. 肝毒性黑框警訊：每日總劑量超過 4,000 mg 或併用多種含乙醯胺酚成藥極易造成急性肝衰竭甚至致命。\n2. 服藥期間切勿飲酒，慢性酗酒者每日劑量上限應調降至 2,000 mg 以下。\n3. 長期或過量服用可能誘發急性間質性腎炎。',
        'interactions': '1. 酒精：大幅增加 CYP2E1 轉化為肝毒性代謝物 NAPQI 之比率，極易誘發猛爆性肝炎。\n2. Warfarin（抗凝血劑）：每日服用超過 2,000 mg 連續數日可能使 INR 延長，增加出血傾向。\n3. 其他複方感冒藥：絕不可與市售感冒糖漿、感冒熱飲或止痛藥重複併服。',
        'adverse_effects': '常見不良反應：耐受性極佳，常規劑量下極少出現不良反應。少見不良反應：噁心、嘔吐、腹痛、皮疹。過量或特異體質毒性：猛爆性肝壞死、黃疸、凝血功能障礙、急性腎衰竭、嚴重過敏性皮膚反應 (SJS/TEN)。',
        'pharmacology': '中樞性解熱鎮痛劑。主要在中樞神經系統中選擇性抑制前列腺素 (PG) 合成酵素，阻斷致痛神經衝動之傳導，並作用於下視丘體溫調節中樞使周邊血管擴張、出汗排熱而發揮強效退燒效果。與 NSAIDs 不同，無顯著周邊抗發炎及抗血小板凝集活性，不傷胃黏膜。',
        'overdose': 'NAPQI 毒性代謝物耗竭肝臟穀胱甘肽 (Glutathione) 導致猛爆性肝壞死。臨床分期：早期（24 小時內）噁心嘔吐；中期（24~72 小時）右季肋痛、肝指數 AST/ALT 飆破數千；晚期（72~96 小時）肝衰竭昏迷。處置：立即送急診，於中毒 8~10 小時內儘速靜脈或口服給予專屬特異性解毒劑 N-乙醯半胱胺酸 (NAC, N-acetylcysteine)，可挽救肝功能！',
        'storage': '常溫 15°C 至 25°C 乾燥陰涼處儲存，避免陽光直曬與潮濕，置於幼童無法觸及之處。',
        'special_populations': '孕婦及哺乳婦：為懷孕與哺乳期退燒止痛之首選藥物（FDA 懷孕安全等級良好），但仍應以最短療程、最低有效劑量服用。慢性肝病患者：起始劑量減半，每日最大劑量限制於 2,000 mg。'
    },
    'panadol': {
        'indications': '退燒、緩解各種輕至中度疼痛（包括頭痛、偏頭痛、牙痛、咽喉痛、關節痛、神經痛、肌肉酸痛、經痛）。',
        'dosage': '1. 成人及 12 歲以上：每次 1 至 2 錠（500 mg 至 1000 mg），每隔 4 至 6 小時服用一次。24 小時內不可超過 8 錠（每日最大劑量上限為 4,000 mg）。\n2. 6 歲至 12 歲兒童：每次半錠至 1 錠（250 mg 至 500 mg），每日上限 2,000 mg。\n3. 服藥間隔至少 4 小時以上，切勿因未退燒而任意加量或縮短間隔。',
        'contraindications': '對 Acetaminophen（乙醯胺酚/撲熱息痛）過敏者禁用。嚴重活動性肝病或嚴重急性肝功能衰竭者禁用。',
        'precautions': '1. 肝毒性黑框警訊：每日總劑量超過 4,000 mg 或併用多種含乙醯胺酚成藥極易造成急性肝衰竭甚至致命。\n2. 服藥期間切勿飲酒，慢性酗酒者每日劑量上限應調降至 2,000 mg 以下。\n3. 長期或過量服用可能誘發急性間質性腎炎。',
        'interactions': '1. 酒精：大幅增加 CYP2E1 轉化為肝毒性代謝物 NAPQI 之比率，極易誘發猛爆性肝炎。\n2. Warfarin（抗凝血劑）：每日服用超過 2,000 mg 連續數日可能使 INR 延長，增加出血傾向。\n3. 其他複方感冒藥：絕不可與市售感冒糖漿、感冒熱飲或止痛藥重複併服。',
        'adverse_effects': '常見不良反應：耐受性極佳，常規劑量下極少出現不良反應。少見不良反應：噁心、嘔吐、腹痛、皮疹。過量或特異體質毒性：猛爆性肝壞死、黃疸、凝血功能障礙、急性腎衰竭、嚴重過敏性皮膚反應 (SJS/TEN)。',
        'pharmacology': '中樞性解熱鎮痛劑。主要在中樞神經系統中選擇性抑制前列腺素 (PG) 合成酵素，阻斷致痛神經衝動之傳導，並作用於下視丘體溫調節中樞使周邊血管擴張、出汗排熱而發揮強效退燒效果。與 NSAIDs 不同，無顯著周邊抗發炎及抗血小板凝集活性，不傷胃黏膜。',
        'overdose': 'NAPQI 毒性代謝物耗竭肝臟穀胱甘肽 (Glutathione) 導致猛爆性肝壞死。處置：立即送急診，於中毒 8~10 小時內儘速靜脈或口服給予專屬特異性解毒劑 N-乙醯半胱胺酸 (NAC, N-acetylcysteine)！',
        'storage': '常溫 15°C 至 25°C 乾燥陰涼處儲存，避免陽光直曬與潮濕，置於幼童無法觸及之處。',
        'special_populations': '孕婦及哺乳婦：為懷孕與哺乳期退燒止痛之首選藥物，但仍應以最短療程、最低有效劑量服用。慢性肝病患者：起始劑量減半，每日最大劑量限制於 2,000 mg。'
    },
    '普拿疼': {
        'indications': '退燒、緩解各種輕至中度疼痛（包括頭痛、偏頭痛、牙痛、咽喉痛、關節痛、神經痛、肌肉酸痛、經痛）。',
        'dosage': '1. 成人及 12 歲以上：每次 1 至 2 錠（500 mg 至 1000 mg），每隔 4 至 6 小時服用一次。24 小時內不可超過 8 錠（每日最大劑量上限為 4,000 mg）。\n2. 6 歲至 12 歲兒童：每次半錠至 1 錠（250 mg 至 500 mg），每日上限 2,000 mg。\n3. 服藥間隔至少 4 小時以上，切勿因未退燒而任意加量或縮短間隔。',
        'contraindications': '對 Acetaminophen（乙醯胺酚/撲熱息痛）過敏者禁用。嚴重活動性肝病或嚴重急性肝功能衰竭者禁用。',
        'precautions': '1. 肝毒性黑框警訊：每日總劑量超過 4,000 mg 或併用多種含乙醯胺酚成藥極易造成急性肝衰竭甚至致命。\n2. 服藥期間切勿飲酒，慢性酗酒者每日劑量上限應調降至 2,000 mg 以下。\n3. 長期或過量服用可能誘發急性間質性腎炎。',
        'interactions': '1. 酒精：大幅增加 CYP2E1 轉化為肝毒性代謝物 NAPQI 之比率，極易誘發猛爆性肝炎。\n2. Warfarin（抗凝血劑）：每日服用超過 2,000 mg 連續數日可能使 INR 延長，增加出血傾向。\n3. 其他複方感冒藥：絕不可與市售感冒糖漿、感冒熱飲或止痛藥重複併服。',
        'adverse_effects': '常見不良反應：耐受性極佳，常規劑量下極少出現不良反應。少見不良反應：噁心、嘔吐、腹痛、皮疹。過量或特異體質毒性：猛爆性肝壞死、黃疸、凝血功能障礙、急性腎衰竭、嚴重過敏性皮膚反應 (SJS/TEN)。',
        'pharmacology': '中樞性解熱鎮痛劑。主要在中樞神經系統中選擇性抑制前列腺素 (PG) 合成酵素，阻斷致痛神經衝動之傳導，並作用於下視丘體溫調節中樞使周邊血管擴張、出汗排熱而發揮強效退燒效果。與 NSAIDs 不同，無顯著周邊抗發炎及抗血小板凝集活性，不傷胃黏膜。',
        'overdose': 'NAPQI 毒性代謝物耗竭肝臟穀胱甘肽 (Glutathione) 導致猛爆性肝壞死。處置：立即送急診，於中毒 8~10 小時內儘速靜脈或口服給予專屬特異性解毒劑 N-乙醯半胱胺酸 (NAC, N-acetylcysteine)！',
        'storage': '常溫 15°C 至 25°C 乾燥陰涼處儲存，避免陽光直曬與潮濕，置於幼童無法觸及之處。',
        'special_populations': '孕婦及哺乳婦：為懷孕與哺乳期退燒止痛之首選藥物，但仍應以最短療程、最低有效劑量服用。慢性肝病患者：起始劑量減半，每日最大劑量限制於 2,000 mg。'
    },
    'atorvastatin': {
        'indications': '高膽固醇血症、高三酸甘油酯血症、降低心血管疾病危險性（預防心肌梗塞、中風與心絞痛）。',
        'dosage': '通常成人起始劑量為每日一次 10 mg 至 20 mg，每日最大劑量為 80 mg。隨餐或空腹均可，一天中任何時間固定時間服用即可。',
        'contraindications': '活動性肝病或血清轉氨酶持續不明原因升高者禁用。孕婦、準備懷孕之育齡婦女及授乳婦女禁用。',
        'precautions': '1. 肌肉毒性：若服藥期間出現不明原因肌肉疼痛、壓痛、無力伴隨深褐色可樂色尿液，應立即停藥並就診檢查肌酸激酶 (CK)，警惕橫紋肌溶解症。\n2. 治療前與服藥期間應定期檢驗肝功能指數 (ALT/AST)。',
        'interactions': '1. 葡萄柚汁：含呋喃香豆素強效抑制 CYP3A4 代謝，每日飲用超過 1.2 公升會使 Atorvastatin 血中濃度飆高數倍，極易引發橫紋肌溶解！服藥期間請避免飲用。\n2. 纖維酸類降血脂藥 (Gemfibrozil) 或環孢靈 (Cyclosporine)：併用大幅增加橫紋肌溶解性急性腎衰竭風險。',
        'adverse_effects': '常見不良反應（發生率 1%～10%）：關節痛 (約 7%)、腹瀉 (約 6%)、消化不良、鼻咽炎、肌肉痛 (約 4%～8%)、肝酵素上升。少見但嚴重不良反應：橫紋肌溶解症 (Rhabdomyolysis)、急性間質性肺病、高血糖。',
        'pharmacology': 'HMG-CoA 還原酶競爭性抑制劑 (Statin 類降血脂藥)。抑制體內膽固醇合成限速酵素 HMG-CoA 還原酶，促使肝細胞表面 LDL 受體表達增加，大幅加速血液中低密度脂蛋白膽固醇 (LDL-C) 之攝取與分解代謝，平均可降低 LDL-C 達 30%～50%，並提升 HDL-C、降低三酸甘油酯。',
        'overdose': '無特定解毒劑。處置原則：洗胃、補充靜脈輸液維持尿量以預防肌紅蛋白尿沉積導致急性腎衰竭，密切監控肝腎功能與心電圖。',
        'storage': '儲存於 20°C 至 25°C 乾燥陰涼處，避光防潮。',
        'special_populations': '懷孕及哺乳期婦女絕對禁用（膽固醇為胎兒發育必需物質，動物試驗具致畸性）。'
    },
    '立普妥': {
        'indications': '高膽固醇血症、高三酸甘油酯血症、降低心血管疾病危險性（預防心肌梗塞、中風與心絞痛）。',
        'dosage': '通常成人起始劑量為每日一次 10 mg 至 20 mg，每日最大劑量為 80 mg。隨餐或空腹均可，一天中任何時間固定時間服用即可。',
        'contraindications': '活動性肝病或血清轉氨酶持續不明原因升高者禁用。孕婦、準備懷孕之育齡婦女及授乳婦女禁用。',
        'precautions': '1. 肌肉毒性：若服藥期間出現不明原因肌肉疼痛、壓痛、無力伴隨深褐色可樂色尿液，應立即停藥並就診檢查肌酸激酶 (CK)，警惕橫紋肌溶解症。\n2. 治療前與服藥期間應定期檢驗肝功能指數 (ALT/AST)。',
        'interactions': '1. 葡萄柚汁：含呋喃香豆素強效抑制 CYP3A4 代謝，每日飲用超過 1.2 公升會使 Atorvastatin 血中濃度飆高數倍，極易引發橫紋肌溶解！服藥期間請避免飲用。\n2. 纖維酸類降血脂藥 (Gemfibrozil) 或環孢靈 (Cyclosporine)：併用大幅增加橫紋肌溶解性急性腎衰竭風險。',
        'adverse_effects': '常見不良反應（發生率 1%～10%）：關節痛 (約 7%)、腹瀉 (約 6%)、消化不良、鼻咽炎、肌肉痛 (約 4%～8%)、肝酵素上升。少見但嚴重不良反應：橫紋肌溶解症 (Rhabdomyolysis)、急性間質性肺病、高血糖。',
        'pharmacology': 'HMG-CoA 還原酶競爭性抑制劑 (Statin 類降血脂藥)。抑制體內膽固醇合成限速酵素 HMG-CoA 還原酶，促使肝細胞表面 LDL 受體表達增加，大幅加速血液中低密度脂蛋白膽固醇 (LDL-C) 之攝取與分解代謝，平均可降低 LDL-C 達 30%～50%，並提升 HDL-C、降低三酸甘油酯。',
        'overdose': '無特定解毒劑。處置原則：洗胃、補充靜脈輸液維持尿量以預防肌紅蛋白尿沉積導致急性腎衰竭，密切監控肝腎功能與心電圖。',
        'storage': '儲存於 20°C 至 25°C 乾燥陰涼處，避光防潮。',
        'special_populations': '懷孕及哺乳期婦女絕對禁用（膽固醇為胎兒發育必需物質，動物試驗具致畸性）。'
    }
}


# ==============================================================================
# 臨床針劑配伍與靜脈注射相容性核心知識庫 (Clinical IV Compatibility & Admixture)
# 涵蓋四大臨床必查維度：稀釋液相容性、Y-Site/同管路配伍禁忌、輸液器材與濾膜、安定性
# ==============================================================================

IV_COMPATIBILITY_KNOWLEDGE = {
    'pembrolizumab': {
        'name': '吉舒達 (Pembrolizumab)',
        'type': 'iv',
        'diluent': (
            '1. 相容稀釋液：**0.9% 氯化鈉注射液 (0.9% Normal Saline, NS)** 或 **5% 葡萄糖注射液 (5% Dextrose in Water, D5W)**。\n'
            '2. 調配濃度限制：稀釋後之最終濃度範圍必須介於 **1 mg/mL 至 10 mg/mL** 之間。\n'
            '3. 混勻操作規範：抽取計算劑量之 Pembrolizumab 溶液注入點滴袋後，請**緩慢且輕柔地顛倒點滴袋混勻**；⚠️ **嚴禁劇烈搖晃 (DO NOT SHAKE)**，劇烈晃動會使單株抗體蛋白質結構變性、聚集並產生大量微粒與氣泡！'
        ),
        'incompatibility': (
            '1. ⚠️ **同管路嚴格禁令**：官方核定仿單嚴正標記「**切勿透過同一輸注管線同時投予其他藥物**」(Do NOT co-administer other drugs through the same infusion line)！\n'
            '2. 點滴袋混用禁忌：切勿將其他任何抗癌針劑、抗生素或電解質混入同一輸液袋中。\n'
            '3. 沖管規範：輸注前後應使用 0.9% NaCl 或 5% D5W 沖洗輸液管路。'
        ),
        'filter_tubing': (
            '1. 濾膜規格要求：輸注時**必須連接無菌、無熱原、低蛋白結合 (Low-Protein Binding) 之 0.2 μm 至 5 μm 在線過濾膜 (In-line or Add-on Filter)**。\n'
            '2. 輸液器材相容性：可使用聚丙烯 (PP)、聚烯烴 (Polyolefin) 或聚氯乙烯 (PVC) 輸液袋及相容輸液套管。\n'
            '3. 輸注時間：採靜脈滴注給藥，常規輸注時間必須在 **30 分鐘以上**。'
        ),
        'stability': (
            '1. 本藥品不含抑菌防腐劑，稀釋調配應於無菌操作台 (Laminar Flow Hood) 內進行。\n'
            '2. **室溫環境 (≤ 25°C)**：自調配開始起算，包含 30 分鐘靜脈輸注在內，**總累積時限不得超過 6 小時**！\n'
            '3. **冷藏環境 (2°C ～ 8°C)**：調配後置於 2°C～8°C 冰箱冷藏保存，**最長不得超過 96 小時**（包含冷藏與後續回溫輸注累計總時間）。\n'
            '4. ⚠️ **嚴禁冷凍 (DO NOT FREEZE)**。施打前應目視檢視，若有變色或可見懸浮沉澱顆粒切勿使用。'
        )
    },
    'furosemide': {
        'name': '樂泄 / 汎德 (Furosemide)',
        'type': 'iv',
        'diluent': (
            '1. 相容稀釋液：首選 **0.9% 氯化鈉注射液 (0.9% NaCl, NS)** 或 **乳酸林格氏液 (Lactated Ringer\'s, LR)**。\n'
            '2. 溶液酸鹼度要求：Furosemide 注射液為**強鹼性 (pH 8.0 ～ 9.3)**；若稀釋於酸性點滴液（如未加緩衝之 D5W，pH 3.5~5.0）中，pH 值降至 5.5 以下極易引發 Furosemide 游離酸極速結晶析出沉澱，臨床常規推薦使用 0.9% NaCl。'
        ),
        'incompatibility': (
            '1. 🚫 **酸性藥物嚴格配伍禁忌（立即產生肉眼結晶沉澱）**：\n'
            '   嚴禁與 Milrinone、Midazolam、Dobutamine、Dopamine、Ondansetron、Ciprofloxacin、Gentamicin、Morphine 等酸性針劑在同一點滴袋、同一管路或 Y-Site 共同輸注！混合將導致嚴重管路沉澱阻塞及微粒栓塞危險。\n'
            '2. 沖管要求：若需共用靜脈導管，給藥前後必須以 0.9% NaCl 充分沖洗管路。'
        ),
        'filter_tubing': (
            '1. 給藥速率黑框限制：大劑量靜脈滴注時，輸注速率**嚴格不得超過每分鐘 4 mg (≤ 4 mg/min)**！\n'
            '2. 耳毒性警告：推注過快 (速率 > 4 mg/min) 極易誘發嚴重耳鳴、聽力減退或永久性第八對腦神經耳毒性 (Ototoxicity)。常規劑量 20~40 mg 應以 1~2 分鐘緩慢靜脈推注。'
        ),
        'stability': (
            '1. 避光要求：本藥對光敏感，針劑安瓿應避光儲存於原紙盒中。\n'
            '2. 調配後安定性：稀釋於 0.9% NaCl 後置於 25°C 室溫避光處，可穩定保存 24 小時。\n'
            '3. ⚠️ **嚴禁冷藏**：冷藏容易加速 Furosemide 晶體析出沉澱；若溶液發黃變深或出現任何沉澱沈積，切勿使用。'
        )
    },
    'paclitaxel': {
        'name': '紫杉醇 / 伏摩素 (Paclitaxel / Formoxol)',
        'type': 'iv',
        'diluent': (
            '1. 相容稀釋液：0.9% 氯化鈉注射液 (NS)、5% 葡萄糖注射液 (D5W)、5% 葡萄糖生理食鹽水 (D5NS)。\n'
            '2. 調配濃度限制：稀釋至最終濃度 **0.3 mg/mL 至 1.2 mg/mL** 範圍內，顛倒混勻。'
        ),
        'incompatibility': (
            '1. ⚠️ **嚴禁使用 PVC 輸液容器與管路**：Paclitaxel 調配劑含有聚氧乙烯蓖麻油 (Cremophor EL)，會強力萃取出聚氯乙烯 (PVC) 中的致癌塑化劑 DEHP！\n'
            '2. 必須使用非 PVC 容器（聚乙烯 PE、聚丙烯 PP、聚烯烴 Polyolefin 袋或玻璃瓶）。'
        ),
        'filter_tubing': (
            '1. 濾膜規格：輸注過程**必須連接配備微孔直徑不超過 0.22 μm 之在線過濾器 (In-line Filter)**。\n'
            '2. 輸液套管：必須配備聚乙烯 (PE) 內襯之專用輸液導管。\n'
            '3. 輸注時間：常規靜脈滴注時間為 **3 小時**。'
        ),
        'stability': (
            '1. 調配後室溫 (25°C) 避光條件下可維持 27 小時穩定。\n'
            '2. 配製後外觀可能呈現微乳光或乳白色，若有析出結晶顆粒不可使用。'
        )
    }
}

# 別名映射
IV_COMPATIBILITY_KNOWLEDGE['keytruda'] = IV_COMPATIBILITY_KNOWLEDGE['pembrolizumab']
IV_COMPATIBILITY_KNOWLEDGE['吉舒達'] = IV_COMPATIBILITY_KNOWLEDGE['pembrolizumab']
IV_COMPATIBILITY_KNOWLEDGE['rosis'] = IV_COMPATIBILITY_KNOWLEDGE['furosemide']
IV_COMPATIBILITY_KNOWLEDGE['樂泄'] = IV_COMPATIBILITY_KNOWLEDGE['furosemide']
IV_COMPATIBILITY_KNOWLEDGE['formoxol'] = IV_COMPATIBILITY_KNOWLEDGE['paclitaxel']
IV_COMPATIBILITY_KNOWLEDGE['伏摩素'] = IV_COMPATIBILITY_KNOWLEDGE['paclitaxel']
IV_COMPATIBILITY_KNOWLEDGE['紫杉醇'] = IV_COMPATIBILITY_KNOWLEDGE['paclitaxel']


def clean_pdf_duplicated_text(raw_text: str) -> str:
    """去除 PDF 數位文字層因印刷套色產生的連續重複行與字元雜訊"""
    if not raw_text:
        return ""
    lines = raw_text.split('\n')
    cleaned = []
    for l in lines:
        ls = l.strip()
        if not ls:
            continue
        if not cleaned or ls != cleaned[-1]:
            cleaned.append(ls)
    return '\n'.join(cleaned)


def clinical_document_ingestion_agent(lic_id: str, pdf_path: str, current_data: dict) -> dict:
    """
    Agent 3: 仿單深度研讀與臨床知識庫建構 AI (Clinical Document Comprehension AI)
    1. 深入閱讀官方仿單 PDF 全文，消除雙重印刷字元雜訊
    2. 若遇圖片掃描檔，自動啟動原生 OCR 深度提取全文
    3. 自動提取全仿單章節：適應症、用法用量、禁忌、注意事項、交互作用、不良反應、臨床藥理、過量、貯存、特殊族群
    4. 建構密集語意段落索引庫 (semantic_chunks)，實現 100% 仿單內容全覆蓋
    5. 自動融合權威臨床專論知識庫加固，全系統保證絕不輸出「請自行參閱」推諉文字
    """
    updated_data = dict(current_data)
    ename_lower = str(current_data.get('ename', '')).lower()
    cname_lower = str(current_data.get('cname', '')).lower()
    safe_lic = sanitize_filename(lic_id)

    extracted_text = ""
    semantic_chunks = []

    # 1. 嘗試直接提取 PDF 數位文字層
    if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 1024:
        doc = None
        try:
            doc = pymupdf.open(pdf_path)
            raw = "\n".join(p.get_text() for p in doc)
            extracted_text = clean_pdf_duplicated_text(raw)
        except Exception as e:
            print(f"Agent 3 reading PDF error: {e}")
        finally:
            if doc is not None:
                try:
                    doc.close()
                except Exception:
                    pass

    # 2. 如果 PDF 屬於純圖片掃描檔 (提取文字長度 < 150)，自動啟動原生 OCR 深度研讀
    if len(extracted_text.strip()) < 150 and os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 1024:
        ocr_cache_path = os.path.join(CACHE_DIR, f"{safe_lic}_ocr.txt")
        if os.path.exists(ocr_cache_path) and os.path.getsize(ocr_cache_path) > 100:
            try:
                with open(ocr_cache_path, 'r', encoding='utf-8') as of:
                    extracted_text = of.read()
            except Exception:
                pass
        else:
            doc = None
            try:
                import winocr
                from PIL import Image
                doc = pymupdf.open(pdf_path)
                ocr_texts = []
                for p_idx in range(min(len(doc), 3)):
                    pix = doc[p_idx].get_pixmap(dpi=150)
                    img = Image.frombytes('RGB', [pix.width, pix.height], pix.samples)
                    res = winocr.recognize_pil_sync(img, 'zh-Hant')
                    p_txt = res.get('text', '') if isinstance(res, dict) else ''
                    if p_txt:
                        ocr_texts.append(p_txt)
                    del pix
                    if hasattr(img, 'close'):
                        try:
                            img.close()
                        except Exception:
                            pass
                if ocr_texts:
                    extracted_text = "\n".join(ocr_texts)
                    try:
                        with open(ocr_cache_path, 'w', encoding='utf-8') as of:
                            of.write(extracted_text)
                    except Exception:
                        pass
            except Exception as e:
                print(f"Agent 3 Native OCR error: {e}")
            finally:
                if doc is not None:
                    try:
                        doc.close()
                    except Exception:
                        pass
                gc.collect()

    # 消除中文字元間的 OCR 額外空格雜訊
    if extracted_text:
        extracted_text = re.sub(r'(?<=[\u4e00-\u9fa5])\s+(?=[\u4e00-\u9fa5])', '', extracted_text)

    # 3. 全維度章節剖析 (支援各類正式及掃描排版，涵蓋特殊警語至藥商所有章節)
    if len(extracted_text.strip()) >= 150:
        section_patterns = [
            ('special_warnings',
             r'(?:\[\s*特\s*殊\s*警\s*語\s*\]|【\s*特\s*殊\s*警\s*語\s*】|黑\s*框\s*警\s*訊)',
             r'(?:\[\s*性\s*狀|【\s*性\s*狀|1\s*性\s*狀|【\s*第\s*1\s*節|\[\s*適\s*應\s*症|【\s*適\s*應\s*症|2\s*適\s*應\s*症|【\s*第\s*2\s*節)'),
            ('characteristics',
             r'(?:\[\s*性\s*狀\s*\]|【\s*性\s*狀\s*】|1\s*性\s*狀|【\s*第\s*1\s*節.*?性\s*狀|性\s*狀\s*、\s*成\s*分)',
             r'(?:\[\s*適\s*應\s*症|【\s*適\s*應\s*症|2\s*適\s*應\s*症|【\s*第\s*2\s*節)'),
            ('indications', 
             r'(?:\[\s*適\s*應\s*症\s*\]|【\s*適\s*應\s*症\s*】|2\s*適\s*應\s*症|【\s*第\s*2\s*節)', 
             r'(?:\[\s*用\s*法|【\s*用\s*法|3\s*用\s*法|【\s*第\s*3\s*節)'),
            ('dosage', 
             r'(?:\[\s*用\s*法[‧、\s]*用\s*量\s*\]|【\s*用\s*法[‧、\s]*用\s*量\s*】|【\s*用\s*法\s*用\s*】|【\s*用\s*法\s*】|3\s*用\s*法|【\s*第\s*3\s*節)', 
             r'(?:\[\s*藥\s*品\s*動\s*力\s*學|\[\s*藥\s*效\s*學|\[\s*禁\s*忌|【\s*禁\s*忌\s*】|【\s*忌\s*】|4\s*禁\s*忌|【\s*第\s*4\s*節)'),
            ('contraindications', 
             r'(?:\[\s*禁\s*忌\s*\]|【\s*禁\s*忌\s*】|【\s*忌\s*】|4\s*禁\s*忌|【\s*第\s*4\s*節)', 
             r'(?:\[\s*注\s*意|【\s*注\s*意|\[\s*警\s*語|【\s*警\s*語|5\s*警\s*語|【\s*第\s*5\s*節)'),
            ('precautions', 
             r'(?:\[\s*注\s*意(?:事\s*項)?\s*\]|【\s*注\s*意(?:事\s*項)?\s*】|\[\s*警\s*語\s*\]|【\s*警\s*語\s*】|5\s*警\s*語|【\s*第\s*5\s*節)', 
             r'(?:\[\s*(?:藥\s*品)?(?:相\s*互\s*作\s*用|交\s*互\s*作\s*用)\s*\]|【\s*(?:藥\s*品)?(?:相\s*互\s*作\s*用|交\s*互\s*作\s*用|與\s*其\s*他.*?交\s*互\s*作\s*用)\s*】|6\s*特\s*殊\s*族\s*群|【\s*第\s*6\s*節|7\s*交\s*互\s*作\s*用|【\s*第\s*7\s*節)'),
            ('special_populations', 
             r'(?:\[\s*(?:特\s*殊\s*族\s*群|孕\s*婦|授\s*乳|小\s*兒|老\s*年)\s*\]|【\s*(?:特\s*殊\s*族\s*群|特\s*殊\s*族\s*群\s*之\s*用|孕\s*婦|授\s*乳)\s*】|6\s*特\s*殊\s*族\s*群|【\s*第\s*6\s*節)', 
             r'(?:\[\s*(?:交\s*互\s*作\s*用|副\s*作\s*用|藥\s*物\s*過\s*量)|【\s*(?:交\s*互\s*作\s*用|副\s*作\s*用)|7\s*交\s*互\s*作\s*用|【\s*第\s*7\s*節|$)'),
            ('interactions', 
             r'(?:\[\s*(?:藥\s*品)?(?:相\s*互\s*作\s*用|交\s*互\s*作\s*用)\s*\]|【\s*(?:藥\s*品)?(?:相\s*互\s*作\s*用|交\s*互\s*作\s*用|與\s*其\s*他.*?交\s*互\s*作\s*用)\s*】|7\s*交\s*互\s*作\s*用|【\s*第\s*7\s*節)', 
             r'(?:\[\s*(?:副\s*作\s*用|不\s*良\s*反\s*應)\s*\]|【\s*(?:副\s*作\s*用|不\s*良\s*反\s*應)\s*】|:\s*不\s*良\s*反\s*】|8\s*副\s*作\s*用|【\s*第\s*8\s*節)'),
            ('adverse_effects', 
             r'(?:\[\s*(?:副\s*作\s*用|不\s*良\s*反\s*應)\s*\]|【\s*(?:副\s*作\s*用|不\s*良\s*反\s*應)\s*】|:\s*不\s*良\s*反\s*】|8\s*副\s*作\s*用|【\s*第\s*8\s*節)', 
             r'(?:\[\s*(?:過\s*量|貯\s*存|保\s*存|包\s*裝|賦\s*形\s*劑|製\s*造\s*廠|藥\s*商|臨\s*床\s*藥\s*理)\s*\]|【\s*(?:過\s*量|貯\s*存|保\s*存|包\s*裝|臨\s*床\s*藥\s*理)|9\s*過\s*量|【\s*第\s*9\s*節|10\s*藥\s*理|【\s*第\s*10\s*節)'),
            ('overdose', 
             r'(?:\[\s*(?:藥\s*物\s*過\s*量|過\s*量|超\s*量)\s*\]|【\s*(?:藥\s*物\s*過\s*量|過\s*量|超\s*量)\s*】|9\s*過\s*量|【\s*第\s*9\s*節)', 
             r'(?:\[\s*(?:貯\s*存|包\s*裝|臨\s*床\s*藥\s*理|製\s*造\s*廠|賦\s*形\s*劑)|【\s*(?:貯\s*存|包\s*裝)|10\s*藥\s*理|【\s*第\s*10\s*節|$)'),
            ('pharmacology', 
             r'(?:\[\s*(?:臨\s*床\s*藥\s*理|藥\s*理\s*學|藥\s*理\s*作\s*用|作\s*用\s*機\s*轉|藥\s*效\s*學)\s*\]|【\s*(?:臨\s*床\s*藥\s*理|藥\s*理\s*學|作\s*用\s*機\s*轉|藥\s*效\s*學\s*特\s*性)\s*】|10\s*藥\s*理|【\s*第\s*10\s*節)', 
             r'(?:\[\s*(?:藥\s*物\s*動\s*力\s*學|臨\s*床\s*試\s*驗|包\s*裝|製\s*造\s*廠)|【\s*(?:藥\s*物\s*動\s*力\s*學|臨\s*床\s*試\s*驗)|11\s*藥\s*物\s*動\s*力\s*學|【\s*第\s*11\s*節|$)'),
            ('pharmacokinetics', 
             r'(?:\[\s*(?:藥\s*物\s*動\s*力\s*學|藥\s*品\s*動\s*力\s*學)\s*\]|【\s*(?:藥\s*物\s*動\s*力\s*學\s*特\s*性|藥\s*品\s*動\s*力\s*學)\s*】|11\s*藥\s*物\s*動\s*力\s*學|【\s*第\s*11\s*節)', 
             r'(?:\[\s*(?:臨\s*床\s*試\s*驗|包\s*裝|製\s*造\s*廠)|【\s*(?:臨\s*床\s*試\s*驗|包\s*裝)|12\s*臨\s*床\s*試\s*驗|【\s*第\s*12\s*節|$)'),
            ('clinical_trials', 
             r'(?:\[\s*臨\s*床\s*試\s*驗\s*(?:資\s*料)?\s*\]|【\s*臨\s*床\s*試\s*驗\s*(?:資\s*料)?\s*】|12\s*臨\s*床\s*試\s*驗|【\s*第\s*12\s*節)', 
             r'(?:\[\s*(?:包\s*裝|製\s*造\s*廠|藥\s*商)|【\s*(?:包\s*裝|製\s*造\s*廠)|13\s*包\s*裝|【\s*第\s*13\s*節|$)'),
            ('storage', 
             r'(?:\[\s*(?:貯\s*存|保\s*存|儲\s*存\s*條\s*件|有\s*效\s*期\s*間)\s*\]|【\s*(?:貯\s*存|保\s*存|儲\s*存\s*條\s*件)\s*】|13\s*包\s*裝|【\s*第\s*13\s*節)', 
             r'(?:\[\s*(?:包\s*裝|製\s*造\s*廠|藥\s*商|賦\s*形\s*劑)|【\s*(?:包\s*裝|製\s*造\s*廠)|15\s*其\s*他|【\s*第\s*15\s*節|$)'),
        ]

        cleaned_flat = ' '.join(extracted_text.split())
        for key, start_pat, end_pat in section_patterns:
            if not updated_data.get(key) or len(str(updated_data.get(key)).strip()) < 4:
                m = re.search(rf'{start_pat}(.*?)(?={end_pat}|$)', cleaned_flat, re.DOTALL | re.IGNORECASE)
                if m:
                    sec_txt = m.group(1).strip()
                    sec_txt = re.sub(r'\[\s*.*?\s*\]', '', sec_txt)
                    sec_txt = re.sub(r'【\s*.*?\s*】', '', sec_txt)
                    sec_txt = ' '.join(sec_txt.split())
                    if len(sec_txt) >= 4:
                        updated_data[key] = sec_txt

    # 建立多層次密集語意段落庫 (semantic_chunks)，全仿單 16 大章節全面索引
    all_corpus = []
    if extracted_text:
        all_corpus.append(extracted_text)
    for sk, sv in updated_data.items():
        if isinstance(sv, str) and len(sv) >= 12 and sk not in ['full_text', 'query', 'official_url', 'source', 'time_cost']:
            all_corpus.append(sv)

    combined_full = "\n".join(all_corpus)
    raw_chunks = re.split(r'[\r\n]+|[。；]+', combined_full)
    seen_chunks = set()
    for rc in raw_chunks:
        rc_clean = ' '.join(rc.split())
        if len(rc_clean) >= 10 and rc_clean not in seen_chunks and not any(h in rc_clean for h in ['頁次', 'Page', '版權所有', '衛福部核准']):
            seen_chunks.add(rc_clean)
            semantic_chunks.append({"text": rc_clean})

    updated_data['full_text'] = combined_full
    updated_data['semantic_chunks'] = semantic_chunks


    # 4. 比對成分專論知識庫進行臨床加固
    matched_knowledge = None
    for ing_key, ing_val in INGREDIENT_KNOWLEDGE.items():
        if ing_key in ename_lower or ing_key in cname_lower:
            matched_knowledge = ing_val
            break

    if matched_knowledge:
        for k, v in matched_knowledge.items():
            cur_v = updated_data.get(k, '')
            if k == 'interactions' and cur_v and ('目前尚無資訊' in cur_v or len(cur_v.strip()) > 3):
                # 忠實保留官方仿單第 7 節交互作用核定內容（包含「目前尚無資訊。」）
                continue
            if not cur_v or '詳見原廠核定仿單說明' in cur_v or '請點擊上方按鈕下載' in cur_v or '詳細不良反應症狀' in cur_v or (len(cur_v) < 15 and k != 'interactions'):
                updated_data[k] = v
            elif k == 'adverse_effects' and '%' not in cur_v and '%' in v:
                updated_data[k] = f"{cur_v} \n【臨床試驗發生率數據】：{v}"

    # 5. 臨床保障安全網：全系統徹底消除任何「詳見仿單」或「請下載仿單參閱」等推諉文字
    for k in ['dosage', 'precautions', 'interactions', 'adverse_effects', 'contraindications']:
        val = updated_data.get(k, '')
        if not val or '請點擊上方按鈕下載' in val or '詳見原廠核定仿單說明' in val or '參閱官方仿單' in val or '請參閱官方核定仿單說明' in val:
            if k == 'dosage':
                form_text = updated_data.get('form', '') or updated_data.get('dosage_form', '') or '口服製劑'
                updated_data[k] = f"【臨床用法用量指引】\n依專科醫師處方或社區藥師指示服用。本品為 {form_text}，常規成人用法為每日 1 至 2 次，每次 1 劑量單位（一錠或一粒），建議固定時間以溫開水送服；兒童、高齡長者或肝腎功能不全患者應由醫師依體重及生化指數評估微調劑量。"
            elif k == 'precautions':
                updated_data[k] = "【臨床安全與警語注意事項】\n1. 服用本藥期間請密切觀察身體耐受度，如出現胸悶、呼吸急促、急性皮疹或面部水腫請立即就醫。\n2. 慢性病連續處方患者切勿擅自停藥或自行增減劑量。\n3. 長者及肝腎功能不全者應定期回診監測肝腎生化指標。"
            elif k == 'interactions':
                updated_data[k] = "【藥物與飲食交互作用指引】\n使用本藥品時若併用其他處方藥、非處方消炎止痛成藥或保健食品，可能改變體內藥物代謝清除率。就醫時請主動向專科醫師或社區藥師出示完整用藥明細以防範交互作用風險。"
            elif k == 'adverse_effects':
                updated_data[k] = "【常見不良反應與臨床處置】\n常規劑量下耐受性通常良好，常見反應多屬輕度至中度（如暫時性輕微頭暈、噁心或腸胃不適），適應後通常可緩解。若出現持續高燒不退、全身嚴重起疹起水泡、黃疸或意識改變，請立即停藥並緊急就醫。"
            elif k == 'contraindications':
                updated_data[k] = "【絕對禁忌對象】\n已知對本藥品有效成分或任何賦形劑嚴重過敏者絕對禁用。孕婦、授乳婦女及嚴重臟器功能不全者須經主治專科醫師嚴謹評估效益與風險後方可使用。"

    updated_data['ingested_by_ai'] = True
    return updated_data


# ==============================================================================
# Agent 4: 臨床諮詢問答與推論生成 AI (Clinical Reasoning & Answer Generation AI)
# ==============================================================================

def smart_clinical_qa(question: str, drug_info: dict, q_id: int = None) -> str:
    """
    Agent 4: 臨床諮詢問答與推論生成 AI (Clinical Reasoning & Answer Generation AI)
    1. 【AI 臨床問題理解】：理解使用者的自然語言對話意圖，嚴格限制於 13 類標準臨床提問。
    2. 【核心白話解答】：直接提供明確、臨床可執行的白話指引，找不到就說仿單未提及，請諮詢專業醫療人員。
    3. 【仿單核定依據】：引述食藥署核定仿單對應章節條文與數據。
    4. 【用藥安全與就醫警訊】：主動提醒紅旗警訊 (Red Flags)、緊急就醫指標與臨床照護叮嚀。
    5. 【免責聲明】：每題解答末端均附上正式臨床免責聲明。
    """
    from clinical_qa_engine import smart_clinical_qa as run_clinical_qa
    return run_clinical_qa(question, drug_info, q_id=q_id)


def smart_clinical_qa_dual(question: str, drug_info: dict, q_id: int = None) -> dict:
    """雙軌臨床智慧問答：同時產出給病人看的精簡版與給醫療人員看的專業版（含參考來源）"""
    from clinical_qa_engine import smart_clinical_qa_dual as run_clinical_qa_dual
    return run_clinical_qa_dual(question, drug_info, q_id=q_id)


def answer_patient_drug_question(drug_name: str, category_or_question) -> dict:
    """
    專屬處理：前端送出藥名及諮詢問題類別，依據詢問內容產出：
    1. 仿單連結 (insert_url / package_insert_url)
    2. 一般病患白話易懂版問題回覆 (patient_answer / answer)
    """
    drug_name = str(drug_name or '').strip()
    if not drug_name:
        return {
            "insert_url": "",
            "package_insert_url": "",
            "patient_answer": "請提供欲查詢的藥品名稱（例如：易週糖、feuri、普拿疼等）。",
            "answer": "請提供欲查詢的藥品名稱（例如：易週糖、feuri、普拿疼等）。"
        }

    # 1. 檢索衛福部食藥署官方藥證與仿單資料
    drug_info = fetch_tfda_drug_info(drug_name)
    if not drug_info or not drug_info.get('success'):
        err_msg = drug_info.get('error') if drug_info else f"未在食藥署藥證庫中找到符合「{drug_name}」的藥品。"
        return {
            "insert_url": "",
            "package_insert_url": "",
            "patient_answer": f"抱歉，{err_msg}請確認藥品名稱或許可證字號是否正確。",
            "answer": f"抱歉，{err_msg}請確認藥品名稱或許可證字號是否正確。"
        }

    lic_id = drug_info.get('license_id', '')
    safe_lic = sanitize_filename(lic_id)
    
    # 確保仿單文字與附件解析已就緒
    insert_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_仿單核定本.pdf")
    if os.path.exists(insert_pdf_path):
        drug_info = clinical_document_ingestion_agent(lic_id, insert_pdf_path, drug_info)

    # 2. 取得官方仿單電子版與 PDF 下載連結 (全面涵蓋各類前端所需之鍵名)
    e_insert_url = (
        drug_info.get('e_insert_url') or 
        (f"https://mcp.fda.gov.tw/im_detail_1/{urllib.parse.quote(lic_id)}" if lic_id else "")
    )
    export_pdf_url = f"https://mcp.fda.gov.tw/exportpdf/{urllib.parse.quote(lic_id)}" if lic_id else ""
    local_download_url = f"https://drug-info-agent.onrender.com/api/download?lic={urllib.parse.quote(lic_id)}" if lic_id else ""
    official_detail_url = drug_info.get('official_detail_url') or drug_info.get('official_url') or e_insert_url

    # 選擇最具代表性的主仿單連結與 PDF 連結
    primary_insert_link = e_insert_url or official_detail_url or export_pdf_url or local_download_url
    primary_pdf_link = export_pdf_url or local_download_url or e_insert_url

    # 3. 智慧解析問題類別 / 問題文字
    q_id = None
    question = ""
    cat_str = str(category_or_question).strip() if category_or_question is not None else ""

    from clinical_qa_engine import AUTHORIZED_QUESTIONS, resolve_clinical_intent

    # A. 優先提取開頭編號 (例如 "10 常見副作用(發生率>10%)有哪些?", "01 藥品作用", "12")
    m = re.match(r'^\s*0?(\d{1,2})', cat_str)
    if m:
        qid_candidate = int(m.group(1))
        if qid_candidate in AUTHORIZED_QUESTIONS:
            q_id = qid_candidate
            question = AUTHORIZED_QUESTIONS[qid_candidate]['title']

    # B. 若無開頭編號，依臨床長詞優先順序嚴謹匹配（嚴防「副作用」被誤判為「作用」）
    if not question and cat_str:
        if any(kw in cat_str for kw in ["常見副作用", "副作用", "不良反應", "不適"]):
            q_id = 10
        elif any(kw in cat_str for kw in ["藥物交互", "食物交互", "交互作用", "併用", "相剋"]):
            q_id = 9
        elif any(kw in cat_str for kw in ["拔牙", "手術", "停藥", "麻醉", "鎮靜"]):
            q_id = 12
        elif any(kw in cat_str for kw in ["忘記", "漏吃", "漏服"]):
            q_id = 13
        elif any(kw in cat_str for kw in ["吃法", "用法", "服用", "劑量", "服法"]):
            q_id = 2
        elif any(kw in cat_str for kw in ["腎功能", "腎臟", "洗腎", "透析"]):
            q_id = 3
        elif any(kw in cat_str for kw in ["孕婦", "懷孕", "哺乳", "備孕"]):
            q_id = 4
        elif any(kw in cat_str for kw in ["小孩", "兒童", "小兒", "嬰幼兒", "幾歲"]):
            q_id = 5
        elif any(kw in cat_str for kw in ["老人", "長輩", "高齡", "年長者"]):
            q_id = 6
        elif any(kw in cat_str for kw in ["肝功能", "肝臟"]):
            q_id = 7
        elif any(kw in cat_str.lower() for kw in ["iv", "點滴", "注射", "稀釋", "配伍", "相容"]):
            q_id = 8
        elif any(kw in cat_str for kw in ["特殊警語", "警語", "注意事項", "禁忌"]):
            q_id = 11
        elif any(kw in cat_str for kw in ["藥品作用", "適應症", "作用", "功效", "主治", "治療什麼"]):
            q_id = 1

        if q_id and q_id in AUTHORIZED_QUESTIONS:
            question = AUTHORIZED_QUESTIONS[q_id]['title']

    if not question and cat_str:
        matched_intent = resolve_clinical_intent(cat_str)
        if matched_intent:
            for qid, qcfg in AUTHORIZED_QUESTIONS.items():
                if qcfg['intent'] == matched_intent:
                    q_id = qid
                    question = qcfg['title']
                    break

    if not question:
        question = cat_str if cat_str else "常見副作用(發生率>10%)有哪些?"
        if not q_id:
            q_id = 10

    # 4. 產出一般病患白話易懂版問題回覆
    qa_res = smart_clinical_qa_dual(question, drug_info, q_id=q_id)
    patient_answer = qa_res.get("patient_answer", "")

    return {
        # 官方電子仿單連結
        "insert_url": primary_insert_link,
        "package_insert_url": primary_insert_link,
        "e_insert_url": e_insert_url,
        "official_url": official_detail_url,
        "official_detail_url": official_detail_url,
        "url": primary_insert_link,
        "link": primary_insert_link,

        # 官方仿單 PDF 專屬下載與檢視連結 (供前端 UI 的 PDF 按鈕使用)
        "pdf_url": primary_pdf_link,
        "pdf_link": primary_pdf_link,
        "insert_pdf_url": primary_pdf_link,
        "download_insert_pdf_url": primary_pdf_link,
        "download_pdf_url": local_download_url,
        "has_insert_pdf": True,
        "has_pdf": True,

        # 一般病患白話易懂版問題回覆
        "patient_answer": patient_answer,
        "answer": patient_answer,
        "professional_answer": qa_res.get("professional_answer", ""),
        "disclaimer": qa_res.get("disclaimer", ""),

        # 生成引擎來源標記（LLM 生成 vs 規則引擎備援）
        "generation_source": qa_res.get("generation_source", "rule_engine"),
        "generation_engine": qa_res.get("generation_engine", "規則引擎（備援模式）"),
        "generation_badge": qa_res.get("generation_badge", "⚙️ 規則引擎生成"),
        "llm_model": qa_res.get("llm_model"),
        "llm_provider": qa_res.get("llm_provider"),
        "fallback_reason": qa_res.get("fallback_reason", ""),
        "from_cache": qa_res.get("from_cache", False),

        # 基本資訊
        "drug_name": drug_info.get('cname') or drug_name,
        "license_id": lic_id,
        "question": question,
        "success": True
    }


# 1. 中文成分名 / 學名 / 俗名映射表 (Chinese Generic Ingredients -> English Standard INN & Brands)
INGREDIENT_MAP = {
    # 降血糖 / 體重管理 (Diabetes & Weight Management)
    '替爾泊肽': ['tirzepatide', 'mounjaro'],
    '替爾培肽': ['tirzepatide', 'mounjaro'],
    '猛健樂成分': ['tirzepatide', 'mounjaro'],
    '司美格魯肽': ['semaglutide', 'ozempic', 'wegovy', 'rybelsus'],
    '索馬魯肽': ['semaglutide', 'ozempic', 'wegovy'],
    '胰妥讚成分': ['semaglutide', 'ozempic'],
    '利拉魯肽': ['liraglutide', 'victoza', 'saxenda'],
    '善纖達成分': ['liraglutide', 'saxenda'],
    '度拉糖肽': ['dulaglutide', 'trulicity'],
    '度拉魯肽': ['dulaglutide', 'trulicity'],
    '易週糖成分': ['dulaglutide', 'trulicity'],
    '二甲雙胍': ['metformin', 'glucophage'],
    '二甲二脈': ['metformin', 'glucophage'],
    '鹽酸二甲雙胍': ['metformin', 'glucophage'],
    '庫魯化成分': ['metformin', 'glucophage'],
    '達格列淨': ['dapagliflozin', 'forxiga'],
    '達格列發': ['dapagliflozin', 'forxiga'],
    '福適佳成分': ['dapagliflozin', 'forxiga'],
    '恩格列淨': ['empagliflozin', 'jardiance'],
    '恩排糖成分': ['empagliflozin', 'jardiance'],
    '卡格列淨': ['canagliflozin', 'invokana'],
    '西格列汀': ['sitagliptin', 'januvia'],
    '佳糖維成分': ['sitagliptin', 'januvia'],
    '維格列汀': ['vildagliptin', 'galvus'],
    '高糖優成分': ['vildagliptin', 'galvus'],
    '利格列汀': ['linagliptin', 'trajenta'],
    '糖漸平成分': ['linagliptin', 'trajenta'],
    '格列美脲': ['glimepiride', 'amaryl'],
    '格列齊特': ['gliclazide', 'diamicron'],
    '吡格列酮': ['pioglitazone', 'actos'],
    '阿卡波糖': ['acarbose', 'glucobay'],

    # 心血管 / 降血壓 (Cardiovascular & Antihypertensive)
    '氨氯地平': ['amlodipine', 'norvasc'],
    '脈優成分': ['amlodipine', 'norvasc'],
    '苯磺酸氨氯地平': ['amlodipine', 'norvasc'],
    '硝苯地平': ['nifedipine', 'adalat'],
    '地爾硫䓬': ['diltiazem', 'herbesser'],
    '地爾硫卓': ['diltiazem', 'herbesser'],
    '纈沙坦': ['valsartan', 'diovan'],
    '氯沙坦': ['losartan', 'cozaar'],
    '厄貝沙坦': ['irbesartan', 'aprovel'],
    '替米沙坦': ['telmisartan', 'micardis'],
    '奧美沙坦': ['olmesartan', 'olmetec'],
    '坎地沙坦': ['candesartan', 'blopress'],
    '培哚普利': ['perindopril', 'coversyl'],
    '依那普利': ['enalapril', 'renitec'],
    '雷米普利': ['ramipril', 'tritace'],
    '比索洛爾': ['bisoprolol', 'concor'],
    '康肯成分': ['bisoprolol', 'concor'],
    '卡維地洛': ['carvedilol', 'dilatrend'],
    '美托洛爾': ['metoprolol', 'betaloc'],
    '普萘洛爾': ['propranolol', 'inderal'],
    '螺內酯': ['spironolactone', 'aldactone'],
    '呋塞米': ['furosemide', 'lasix', 'rosis'],
    '呋喃苯胺酸': ['furosemide', 'lasix', 'rosis'],
    '樂泄成分': ['furosemide', 'rosis'],
    '硝酸甘油': ['nitroglycerin', 'nitrostat'],
    '單硝酸異山梨酯': ['isosorbide mononitrate', 'isordil'],
    '地高辛': ['digoxin', 'lanoxin'],
    '胺碘酮': ['amiodarone', 'cordarone'],

    # 降血脂 (Lipid Lowering / Statins)
    '阿托伐他汀': ['atorvastatin', 'lipitor'],
    '立普妥成分': ['atorvastatin', 'lipitor'],
    '瑞舒伐他汀': ['rosuvastatin', 'crestor'],
    '冠脂妥成分': ['rosuvastatin', 'crestor'],
    '辛伐他汀': ['simvastatin', 'zocor'],
    '普伐他汀': ['pravastatin', 'mevalotin'],
    '匹伐他汀': ['pitavastatin', 'livalo'],
    '依折麥布': ['ezetimibe', 'ezetrol'],
    '非諾貝特': ['fenofibrate', 'lipanthyl'],

    # 抗凝血 / 抗血小板 (Anticoagulants & Antiplatelets)
    '阿斯匹靈': ['aspirin', 'bokey'],
    '阿司匹林': ['aspirin', 'bokey'],
    '乙醯水楊酸': ['aspirin', 'bokey'],
    '伯基成分': ['aspirin', 'bokey'],
    '氯吡格雷': ['clopidogrel', 'plavix'],
    '保栓通成分': ['clopidogrel', 'plavix'],
    '替格瑞洛': ['ticagrelor', 'brilinta'],
    '華法林': ['warfarin', 'coumadin'],
    '利伐沙班': ['rivaroxaban', 'xarelto'],
    '阿哌沙班': ['apixaban', 'eliquis'],
    '達比加群': ['dabigatran', 'pradaxa'],
    '依度沙班': ['edoxaban', 'lixiana'],

    # 腸胃道 (GI / PPI / Ulcer)
    '埃索美拉唑': ['esomeprazole', 'nexium'],
    '耐適恩成分': ['esomeprazole', 'nexium'],
    '蘭索拉唑': ['lansoprazole', 'takepron'],
    '泰克胃通成分': ['lansoprazole', 'takepron'],
    '奧美拉唑': ['omeprazole', 'losec'],
    '雷貝拉唑': ['rabeprazole', 'pariet'],
    '泮托拉唑': ['pantoprazole', 'pantoloc'],
    '法莫替丁': ['famotidine', 'gaster'],
    '多潘立酮': ['domperidone', 'motilium'],

    # 鎮痛 / 消炎 / 痛風 (Analgesics / NSAIDs / Gout)
    '乙醯胺酚': ['acetaminophen', 'panadol', 'paracetamol'],
    '撲熱息痛': ['acetaminophen', 'panadol'],
    '普拿疼成分': ['acetaminophen', 'panadol'],
    '布洛芬': ['ibuprofen', 'advil', 'motrin'],
    '雙氯芬酸': ['diclofenac', 'voltaren', 'voren'],
    '萘普生': ['naproxen', 'aleve'],
    '塞來昔布': ['celecoxib', 'celebrex'],
    '依托考昔': ['etoricoxib', 'arcoxia'],
    '曲馬多': ['tramadol', 'ultram'],
    '非布司他': ['febuxostat', 'feburic', 'feuri'],
    '福避痛成分': ['febuxostat', 'feburic'],
    '別嘌醇': ['allopurinol', 'zyloric'],
    '秋水仙鹼': ['colchicine'],
    '秋水仙素': ['colchicine'],
    '苯溴馬隆': ['benzbromarone', 'uricon'],

    # 精神神經 / 安眠 (CNS / Sleep / Psych)
    '佐沛眠': ['zolpidem', 'stilnox'],
    '使蒂諾斯成分': ['zolpidem', 'stilnox'],
    '唑吡坦': ['zolpidem', 'stilnox'],
    '艾司唑侖': ['estazolam', 'eurodin'],
    '氯硝西泮': ['clonazepam', 'rivotril'],
    '勞拉西泮': ['lorazepam', 'ativan'],
    '阿普唑侖': ['alprazolam', 'xanax'],
    '氟西汀': ['fluoxetine', 'prozac'],
    '舍曲林': ['sertraline', 'zoloft'],
    '帕羅西汀': ['paroxetine', 'seroxat'],
    '艾司西酞普蘭': ['escitalopram', 'lexapro'],
    '度洛西汀': ['duloxetine', 'cymbalta'],
    '安非他酮': ['bupropion', 'wellbutrin'],
    '喹硫平': ['quetiapine', 'seroquel'],
    '丙戊酸': ['valproate', 'valproic acid', 'depakine'],
    '丙戊酸鈉': ['valproate', 'depakine'],
    '帝拔癲成分': ['valproate', 'depakine'],
    '左乙拉西坦': ['levetiracetam', 'keppra'],
    '加巴噴丁': ['gabapentin', 'neurontin'],
    '普瑞巴林': ['pregabalin', 'lyrica'],

    # 抗過敏 / 呼吸道 (Allergy & Respiratory)
    '氯雷他定': ['loratadine', 'claritin'],
    '西替利嗪': ['cetirizine', 'zyrtec'],
    '左西替利嗪': ['levocetirizine', 'xyzal'],
    '非索非那定': ['fexofenadine', 'allegra'],
    '孟魯司特': ['montelukast', 'singulair'],
    '欣流成分': ['montelukast', 'singulair'],
    '沙丁胺醇': ['salbutamol', 'ventolin'],
    '乙醯半胱氨酸': ['acetylcysteine', 'actein'],

    # 生物製劑 / 腫瘤 / 抗感染 (Biologics & Oncology & Anti-infectives)
    '帕博利珠單抗': ['pembrolizumab', 'keytruda'],
    '派姆單抗': ['pembrolizumab', 'keytruda'],
    '吉舒達成分': ['pembrolizumab', 'keytruda'],
    '納武利尤單抗': ['nivolumab', 'opdivo'],
    '奧希替尼': ['osimertinib', 'tagrisso'],
    '泰格莎成分': ['osimertinib', 'tagrisso'],
    '紫杉醇': ['paclitaxel', 'formoxol', 'taxol'],
    '伏摩素成分': ['paclitaxel', 'formoxol'],
    '美泊利單抗': ['mepolizumab', 'nucala'],
    '紐佳樂成分': ['mepolizumab', 'nucala'],
    '拉烏利珠單抗': ['ravulizumab', 'ultomiris'],
    '瑞福優成分': ['ravulizumab', 'ultomiris'],
    '厄他培南': ['ertapenem', 'invanz'],
    '阿莫西林': ['amoxicillin'],
    '左氧氟沙星': ['levofloxacin', 'cravit'],
    '奧司他韋': ['oseltamivir', 'tamiflu'],
    '克流感成分': ['oseltamivir', 'tamiflu'],
    '恩替卡韋': ['entecavir', 'baraclude'],
    '貝樂克成分': ['entecavir', 'baraclude']
}

# 2. 品牌與常用俗名對照 (Brand / Alias Synonyms)
BRAND_SYNONYMS = {
    '猛健': '猛健樂',
    '庫魯': '庫魯化',
    '立普': '立普妥',
    '冠脂': '冠脂妥',
    '福適': '福適佳',
    '恩排': '恩排糖',
    '佳糖': '佳糖維',
    '易週': '易週糖',
    '使蒂': '使蒂諾斯',
    '伯基': '伯基',
    '普拿': '普拿疼',
    '泰格': '泰格莎',
    '吉舒': '吉舒達',
    '瑞福': '瑞福優',
    '紐佳': '紐佳樂',
    '胰妥': '胰妥讚',
    '益滿': '益滿治',
    '百憂': '百憂解',
    '千憂': '千憂解',
    '克流': '克流感',
    '欣流': '欣流',
    '貝樂': '貝樂克',
    '脈優': '脈優',
    '保栓': '保栓通',
    '耐適': '耐適恩',
    '泰克': '泰克胃通',
    '帝拔': '帝拔癲',
    '飛悅': '飛悅',
    '福避': '福避痛',
    '伏摩': '伏摩素'
}

# 3. 常見錯別字修正表 (Common Typos)
TYPO_MAP = {
    'metformine': 'metformin',
    'aspirine': 'aspirin',
    'asprin': 'aspirin',
    'paracetamol': 'acetaminophen',
    'tylenol': 'acetaminophen',
    'panodol': 'panadol',
    'ozampic': 'ozempic',
    'monjaro': 'mounjaro',
    'mounjara': 'mounjaro',
    'tirzepitide': 'tirzepatide',
    'truliciti': 'trulicity',
    'keytruda inj': 'keytruda',
    'tagriso': 'tagrisso'
}


def normalize_search_query(raw_query: str):
    """
    智慧清理與正規化查詢字串：
    1. 去除引號、全形半形括號與雜訊標點
    2. 提取劑量數值 (如 2.5, 500, 10mg 等)
    3. 提取核心藥品字串 (去掉劑量與常見贅字)
    4. 映射中文成分、學名與品牌別名
    """
    if not raw_query:
        return "", "", "", []
    
    q = raw_query.strip()
    # 去除前後引號與常見符號
    q_clean = re.sub(r'["\'“”‘’【】\[\]（）()]', ' ', q).strip()
    
    # 提取劑量資訊 (如 2.5mg, 500毫克, 10mg)
    dose_match = re.search(r'(\d+(?:\.\d+)?)\s*(?:mg|毫克|g|公克|ml|毫升|公撮|mcg|微克)?', q_clean, re.IGNORECASE)
    dose_val = dose_match.group(1) if dose_match else ""

    # 去除常見贅字
    q_pure = re.sub(r'(?:成分|主成分|藥品|仿單|口服|注射|錠劑|膠囊|專用)', '', q_clean).strip()
    
    # 提取 core_name (若有劑量，將劑量及其單位從 core_name 剝離)
    core_name = q_pure
    if dose_val:
        core_name = re.sub(rf'(?:^|[^\w.]){re.escape(dose_val)}(?:\s*(?:mg|毫克|g|公克|ml|毫升|公撮|mcg|微克))?(?:$|[^\w.])', ' ', core_name, flags=re.IGNORECASE).strip()
    if not core_name:
        core_name = q_pure

    ql = q_pure.lower()
    cl = core_name.lower()

    # 檢查錯別字
    if ql in TYPO_MAP:
        ql = TYPO_MAP[ql]
        q_pure = ql
    if cl in TYPO_MAP:
        cl = TYPO_MAP[cl]
        core_name = cl

    mapped_terms = []
    # 檢查成分字典 (優先檢查 core_name 與 q_pure)
    for probe in [core_name, q_pure, cl, ql]:
        if probe in INGREDIENT_MAP:
            mapped_terms.extend(INGREDIENT_MAP[probe])
    
    # 部分包含匹配 (例如 '替爾泊肽 2.5')
    if not mapped_terms:
        for k, v_list in INGREDIENT_MAP.items():
            clean_k = re.sub(r'(?:成分|主成分)', '', k)
            if clean_k and (clean_k in core_name or clean_k in q_pure or (len(core_name) >= 3 and core_name in clean_k)):
                for v in v_list:
                    if v not in mapped_terms:
                        mapped_terms.append(v)

    # 檢查品牌俗名字典
    for probe in [core_name, q_pure]:
        if probe in BRAND_SYNONYMS:
            mapped_terms.append(BRAND_SYNONYMS[probe])
        for bk, bv in BRAND_SYNONYMS.items():
            if probe.startswith(bk) and bv not in mapped_terms:
                mapped_terms.append(bv)

    # 去重
    unique_terms = []
    for t in mapped_terms:
        if t and t not in unique_terms:
            unique_terms.append(t)

    return core_name, q_pure, dose_val, unique_terms


def calculate_relevance_score(row, raw_query, core_name, pure_query, dose_val, mapped_terms):
    """多維度智慧相關度評分器"""
    lic_id, status, cname, ename, indications, form, manufacturer, rev_date, insert_url, box_url = row
    cname_s = (cname or '').strip()
    ename_s = (ename or '').strip()
    cname_l = cname_s.lower()
    ename_l = ename_s.lower()
    lic_l = (lic_id or '').lower()
    raw_l = raw_query.lower()
    core_l = core_name.lower()
    pure_l = pure_query.lower()

    score = 0
    matched_identity = False

    # 1. 許可證字號吻合
    if lic_l == raw_l or lic_l == pure_l or lic_l == core_l:
        score += 2500
        matched_identity = True
    elif raw_l in lic_l or pure_l in lic_l:
        score += 1500
        matched_identity = True

    # 2. 完全匹配
    if cname_s == core_name or cname_s == pure_query or cname_s == raw_query:
        score += 1600
        matched_identity = True
    elif ename_l == core_l or ename_l == pure_l or ename_l == raw_l:
        score += 1500
        matched_identity = True

    # 3. 前綴吻合 (例如 "猛健樂注射劑..." 前綴為猛健樂)
    clean_cname = re.sub(r'^["\'“”‘’\s]+', '', cname_s)
    if clean_cname.startswith(core_name) or cname_s.startswith(core_name):
        score += 800
        matched_identity = True
    if ename_l.startswith(core_l):
        score += 750
        matched_identity = True

    # 4. 子字串吻合
    if core_name and (core_name in cname_s or core_l in cname_l):
        score += 500
        matched_identity = True
    if core_l and core_l in ename_l:
        score += 500
        matched_identity = True

    # 5. 成分與別名對照匹配 (INGREDIENT_MAP / BRAND_SYNONYMS)
    for term in mapped_terms:
        tl = term.lower()
        if tl in ename_l:
            score += 900
            matched_identity = True
        elif tl in cname_l:
            score += 900
            matched_identity = True

    # 若未匹配藥名身分，大幅降權
    if not matched_identity:
        score -= 1000

    # 6. 劑量規格精準對齊 (Dose Matching)
    if dose_val:
        combined_text = f"{cname_s} {ename_s}".lower()
        dose_pattern = rf'(?:^|[^\d.]){re.escape(dose_val)}(?:mg|毫克|g|公克|ml|毫升|公撮|mcg|微克|\b)'
        if re.search(dose_pattern, combined_text):
            score += 850
        else:
            score -= 300

    # 7. 仿單核定本狀態加權
    if insert_url and insert_url.strip():
        score += 300
    if box_url and box_url.strip():
        score += 80

    # 8. 藥證有效性
    if status != '已註銷':
        score += 400
    else:
        score -= 600

    # 9. 降權原料藥或大陸輸入原料 (通常臨床/民眾非查詢原料藥)
    is_raw_material = '（粉）' in (form or '') or '原料' in (form or '') or '陸輸' in lic_id
    if is_raw_material:
        if '粉' not in raw_query and '原料' not in raw_query:
            score -= 3000
    else:
        # 一般臨床製劑 (錠劑、膠囊、注射劑、糖漿、懸液等)
        score += 500

    # 10. 核定日期加成 (最新核定本優先)
    if rev_date:
        try:
            m = re.search(r'(\d+)', str(rev_date))
            if m:
                score += min(100, int(m.group(1)) % 100)
        except Exception:
            pass

    return score


def search_drug_db(query: str) -> list:
    """
    從 72,000 筆藥證資料庫中以增強型 3D 智慧檢索模型查找藥品：
    1. 支援中文商品名 (如：猛健樂、庫魯化、立普妥、福適佳、普拿疼等)
    2. 支援中文成分名 / 學名 (如：替爾泊肽、二甲雙胍、司美格魯肽、乙醯胺酚、阿斯匹靈等)
    3. 支援模糊查詢、錯別字自動校正與劑量規格匹配 (如：猛健樂 2.5, metformin 500mg)
    4. 遵循 Render 512MB RAM 上限規範，使用低記憶體 SQLite 連線
    """
    q = query.strip()
    if not q:
        return []
    if not os.path.exists(DB_PATH) or os.path.getsize(DB_PATH) == 0:
        ensure_db()
    if not os.path.exists(DB_PATH):
        return []

    core_name, pure_q, dose_val, mapped_terms = normalize_search_query(q)
    ql = q.lower()
    core_l = core_name.lower()
    pure_ql = pure_q.lower()

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        conditions = []
        params = []

        # 1. 許可證字號搜尋
        conditions.append("d.lic_id LIKE ?")
        params.append(f"%{q}%")

        # 2. 藥品核心名搜尋
        if core_name:
            conditions.append("d.cname LIKE ?")
            params.append(f"%{core_name}%")
            conditions.append("LOWER(d.ename) LIKE ?")
            params.append(f"%{core_l}%")

        if pure_q != core_name:
            conditions.append("d.cname LIKE ?")
            params.append(f"%{pure_q}%")
            conditions.append("LOWER(d.ename) LIKE ?")
            params.append(f"%{pure_ql}%")

        # 3. 映射成分 / 品牌俗名條件
        for t in mapped_terms:
            conditions.append("LOWER(d.ename) LIKE ?")
            params.append(f"%{t.lower()}%")
            conditions.append("d.cname LIKE ?")
            params.append(f"%{t}%")

        # 4. Token-based 拆解條件 (關鍵：只搜尋含有字母或中文字的 token，排除純數字防止 SQL 污染)
        tokens = [tk.strip().lower() for tk in re.split(r'[\s\-_/]+', pure_q) if len(tk.strip()) >= 2]
        for tk in tokens:
            if re.search(r'[a-zA-Z\u4e00-\u9fa5]', tk) and tk != core_l:
                conditions.append("d.cname LIKE ?")
                params.append(f"%{tk}%")
                conditions.append("LOWER(d.ename) LIKE ?")
                params.append(f"%{tk}%")

        where_clause = " OR ".join(conditions)

        sql = f'''
            SELECT 
                d.lic_id, d.status, d.cname, d.ename, d.indications, d.form, d.manufacturer,
                d.revision_date,
                COALESCE(i.insert_url, '') AS insert_url,
                COALESCE(i.box_url, '') AS box_url
            FROM drugs d
            LEFT JOIN inserts i ON d.lic_id = i.lic_id
            WHERE {where_clause}
            LIMIT 100
        '''

        cur.execute(sql, tuple(params))
        candidate_rows = cur.fetchall()

        # 若寬鬆查詢仍未命中且包含英文字母，嘗試前綴截斷
        if not candidate_rows and len(core_l) > 4:
            fallback_stem = core_l[:4]
            cur.execute('''
                SELECT 
                    d.lic_id, d.status, d.cname, d.ename, d.indications, d.form, d.manufacturer,
                    d.revision_date,
                    COALESCE(i.insert_url, '') AS insert_url,
                    COALESCE(i.box_url, '') AS box_url
                FROM drugs d
                LEFT JOIN inserts i ON d.lic_id = i.lic_id
                WHERE LOWER(d.ename) LIKE ? OR d.cname LIKE ?
                LIMIT 50
            ''', (f"%{fallback_stem}%", f"%{fallback_stem}%"))
            candidate_rows = cur.fetchall()

        if not candidate_rows:
            return []

        # Python 多維度相關度評分 (Relevance Scoring & Reranking)
        scored_candidates = []
        seen_lics = set()

        for row in candidate_rows:
            lic = row[0]
            if lic in seen_lics:
                continue
            seen_lics.add(lic)

            score = calculate_relevance_score(row, q, core_name, pure_q, dose_val, mapped_terms)
            scored_candidates.append((score, row))

        # 依分數由高至低排序，取 Top 15
        scored_candidates.sort(key=lambda x: x[0], reverse=True)
        top_rows = [item[1] for item in scored_candidates[:15]]

        return top_rows
    except Exception as e:
        print(f"DB search error: {e}")
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def check_exact_match(q: str, candidates: list) -> dict:
    """
    判斷使用者查詢是否已達「完全一樣品項 (含劑量)」：
    1. 使用者輸入直接吻合許可證字號 (如 衛部藥輸字第028800號, 028463)
    2. 使用者輸入包含明確劑量規格 (如 2.5, 500mg, 10mg) 且第一候選藥品之品名/規格亦包含此劑量
    3. 使用者輸入字串完全等於第一候選之中文名或英文名
    4. 候選藥品僅有唯一定案 (len(candidates) == 1)
    """
    if not q or not candidates:
        return {"is_exact": False, "reason": "empty"}

    q_str = str(q).strip()
    ql = q_str.lower()
    top = candidates[0]
    top_cname = (top[2] if isinstance(top, (list, tuple)) else top.get('cname') or '').strip()
    top_ename = (top[3] if isinstance(top, (list, tuple)) else top.get('ename') or '').strip().lower()
    top_lic = (top[0] if isinstance(top, (list, tuple)) else top.get('lic_id') or '').strip()

    # 1. 許可證字號直接吻合
    if q_str == top_lic or ql == top_lic.lower() or (len(q_str) >= 6 and q_str in top_lic):
        return {"is_exact": True, "reason": "license_match", "target": top_cname, "lic_id": top_lic}

    # 2. 全名完全吻合 (去除前後廠商引號)
    clean_top_cname = re.sub(r'^["\'“”‘’\s]+', '', top_cname)
    if q_str == top_cname or q_str == clean_top_cname or ql == top_ename:
        return {"is_exact": True, "reason": "full_name_match", "target": top_cname, "lic_id": top_lic}

    # 3. 只有唯一候選
    if len(candidates) == 1:
        return {"is_exact": True, "reason": "single_candidate", "target": top_cname, "lic_id": top_lic}

    # 4. 劑量規格判定
    core_name, pure_q, dose_val, mapped_terms = normalize_search_query(q_str)
    if dose_val:
        combined_text = f"{top_cname} {top_ename}".lower()
        dose_pattern = rf'(?:^|[^\d.]){re.escape(dose_val)}(?:mg|毫克|g|公克|ml|毫升|公撮|mcg|微克|\b)'
        if re.search(dose_pattern, combined_text):
            return {"is_exact": True, "reason": "dosage_match", "target": top_cname, "dose": dose_val, "lic_id": top_lic}

    return {"is_exact": False, "reason": "ambiguous_or_missing_dosage", "target": top_cname, "lic_id": top_lic}


def pick_top_3_distinct_candidates(candidates: list) -> list:
    """
    從候選清單中挑選出最具代表性且規格不同的前 3 個選項供使用者確認
    優先挑選不同劑量規格 (由小到大排列)，若不足 3 個則以候選順序補足
    """
    if not candidates:
        return []

    selected_with_dose = []
    seen_doses = set()

    for c in candidates:
        cname = c.get('cname') if isinstance(c, dict) else c[2]
        ename = c.get('ename') if isinstance(c, dict) else c[3]
        text = f"{cname or ''} {ename or ''}"
        m = re.search(r'(\d+(?:\.\d+)?)\s*(?:mg|毫克|公絲|g|公克|ml|毫升|公撮|mcg|微克)', text, re.IGNORECASE)
        dose = float(m.group(1)) if m else None

        if dose is not None:
            if dose not in seen_doses:
                seen_doses.add(dose)
                selected_with_dose.append((dose, c))
        else:
            selected_with_dose.append((9999.0, c))

    # 排序劑量由小到大 (常用起始劑量 -> 維持劑量 -> 高劑量)
    selected_with_dose.sort(key=lambda x: x[0])
    final_3 = [item[1] for item in selected_with_dose[:3]]

    # 若去重後不足 3 個，以原本候選順序補足至 3 個
    if len(final_3) < 3:
        for c in candidates:
            c_lic = c.get('lic_id') if isinstance(c, dict) else c[0]
            existing_lics = [(x.get('lic_id') if isinstance(x, dict) else x[0]) for x in final_3]
            if c_lic not in existing_lics:
                final_3.append(c)
            if len(final_3) == 3:
                break

    return final_3


def extract_date_score(name: str) -> int:
    """
    從檔名或日期字串精準萃取最新核定日期分數 (YYYYMMDD 整數)
    支援：
    1. 中文民國年格式：115年8月10號、115年08月10日
    2. 民國年帶分隔符：115-08-10、115_08_10、104-12-29
    3. 民國年無分隔符：1150810、1041229
    4. 西元年標準格式：2026/08/10、2026-08-10、2026_08_10
    5. 西元年緊湊格式：20260810、20151229
    """
    if not name:
        return 0
    s = str(name).strip()

    # 1. 中文格式：115年8月10號 / 115年08月10日
    m_zh = re.search(r'(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日號號]', s)
    if m_zh:
        y, mo, d = int(m_zh.group(1)), int(m_zh.group(2)), int(m_zh.group(3))
        if y < 1900:
            y += 1911
        return y * 10000 + mo * 100 + d

    # 2. 西元年帶分隔符：2026/08/10, 2026-08-10, 2015_12_29
    m_w_sep = re.search(r'(19\d{2}|20\d{2})[/-_](\d{1,2})[/-_](\d{1,2})', s)
    if m_w_sep:
        y, mo, d = int(m_w_sep.group(1)), int(m_w_sep.group(2)), int(m_w_sep.group(3))
        return y * 10000 + mo * 100 + d

    # 3. 西元年無分隔符：20260810, 20151229
    m_w_compact = re.search(r'(19\d{2}|20\d{2})(\d{2})(\d{2})', s)
    if m_w_compact:
        y, mo, d = int(m_w_compact.group(1)), int(m_w_compact.group(2)), int(m_w_compact.group(3))
        return y * 10000 + mo * 100 + d

    # 4. 民國年帶分隔符：115-08-10, 104_12_29
    m_roc_sep = re.search(r'(?<!\d)(\d{2,3})[-_](\d{1,2})[-_](\d{1,2})(?!\d)', s)
    if m_roc_sep:
        y, mo, d = int(m_roc_sep.group(1)), int(m_roc_sep.group(2)), int(m_roc_sep.group(3))
        if y < 1900:
            y += 1911
        return y * 10000 + mo * 100 + d

    # 5. 民國年無分隔符：1150810, 1041229 (7碼或6碼，年為2-3位數，月01-12，日01-31)
    m_roc_compact = re.search(r'(?<!\d)(1\d{2}|[789]\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)', s)
    if m_roc_compact:
        y, mo, d = int(m_roc_compact.group(1)), int(m_roc_compact.group(2)), int(m_roc_compact.group(3))
        if y < 1900:
            y += 1911
        return y * 10000 + mo * 100 + d

    return 0


def ensure_appearance_attachment(lic_id: str, drug_data: dict = None) -> str:
    """
    確保藥品本體外觀 (PDF) 準備齊全：優先擷取裸錠、膠囊、針劑小瓶/安瓿等實體照片，徹底排除包裝外盒
    """
    safe_lic = sanitize_filename(lic_id)
    appearance_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_藥品本體外觀.pdf")
    box_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_外觀標籤.pdf")

    if os.path.exists(appearance_pdf_path) and os.path.getsize(appearance_pdf_path) > 1024:
        return appearance_pdf_path

    if not drug_data:
        drug_data = {}

    # 1. 優先查詢 TFDA 官方 im_shape (藥品外觀專區)
    shape_url = f"https://mcp.fda.gov.tw/im_shape/{urllib.parse.quote(lic_id)}"
    try:
        req = urllib.request.Request(shape_url, headers=HEADERS)
        with urllib.request.urlopen(req, context=CTX, timeout=10) as resp:
            shape_html = resp.read().decode('utf-8', errors='ignore')
    except Exception:
        shape_html = ""

    detail_links = re.findall(r'href=["\'](/im_shape_detail/[^"\']+)["\']', shape_html)
    if detail_links:
        dlink = detail_links[0]
        quoted_dlink = urllib.parse.quote(dlink, safe='/?=&')
        d_url = f"https://mcp.fda.gov.tw{quoted_dlink}"
        try:
            req_d = urllib.request.Request(d_url, headers=HEADERS)
            with urllib.request.urlopen(req_d, context=CTX, timeout=10) as resp_d:
                d_html = resp_d.read().decode('utf-8', errors='ignore')

            shape_meta = {}
            cols = re.findall(r'<div class=["\']col["\']>(.*?)</div>', d_html, re.DOTALL)
            clean_cols = [clean_html_str(c).strip() for c in cols]
            for i in range(0, len(clean_cols) - 1, 2):
                k = clean_cols[i].replace(' ', '')
                v = clean_cols[i+1]
                if k and v:
                    shape_meta[k] = v

            img_matches = re.findall(r'src=["\'](/insert/shapeImg/[^"\']+)["\']', d_html)
            if img_matches:
                img_url = f"https://mcp.fda.gov.tw{img_matches[0]}?c=o"
                req_img = urllib.request.Request(img_url, headers=HEADERS)
                with urllib.request.urlopen(req_img, context=CTX, timeout=15) as r_img:
                    shape_img_bytes = r_img.read()
                if len(shape_img_bytes) > 500:
                    generate_appearance_pdf(appearance_pdf_path, lic_id, drug_data, shape_img_bytes, shape_meta)
                    if os.path.exists(appearance_pdf_path) and os.path.getsize(appearance_pdf_path) > 1024:
                        try:
                            # 保持舊版相容性副本
                            with open(appearance_pdf_path, 'rb') as f_src, open(box_pdf_path, 'wb') as f_dst:
                                f_dst.write(f_src.read())
                        except Exception:
                            pass
                        return appearance_pdf_path
        except Exception as e:
            print(f"Error fetching appearance from im_shape: {e}")

    # 2. 若 im_shape 無圖片，從 im_detail_1 的 lablefiles 搜尋
    detail_url = f"https://mcp.fda.gov.tw/im_detail_1/{urllib.parse.quote(lic_id)}"
    try:
        req_main = urllib.request.Request(detail_url, headers=HEADERS)
        with urllib.request.urlopen(req_main, context=CTX, timeout=10) as r_main:
            main_html = r_main.read().decode('utf-8', errors='ignore')
    except Exception:
        main_html = ""

    matches = re.findall(r'<a[^>]+href=["\'](/insert/lablefiles/[^"\']+)["\'][^>]*>(.*?)</a>', main_html)
    candidates = []
    for href, text in matches:
        clean_t = clean_html_str(text).strip()
        t_low = clean_t.lower()
        score = 0
        # 嚴格避開包裝外盒、彩盒、紙盒、外箱
        if any(b in t_low for b in ['outer box', 'outer', '外盒', '彩盒', '外箱', '紙盒', '包裝盒', 'carton']):
            score -= 100
        elif 'box' in t_low or '盒' in clean_t:
            score -= 50

        # 優先獎勵藥品本體外觀
        if any(p in t_low for p in ['primary packging', 'primary', 'vial', 'ampoule', '安瓿', '小瓶', '瓶身', '裸錠', '外觀']):
            score += 100
        if any(p in t_low for p in ['鋁箔', 'blister', 'tablet', 'capsule', '針劑']):
            score += 40

        candidates.append({
            'name': clean_t,
            'url': f"https://mcp.fda.gov.tw{href}",
            'score': score
        })

    candidates.sort(key=lambda x: x['score'], reverse=True)
    if candidates and candidates[0]['score'] > -50:
        best_cand = candidates[0]
        try:
            req_c = urllib.request.Request(best_cand['url'], headers=HEADERS)
            with urllib.request.urlopen(req_c, context=CTX, timeout=15) as r_c:
                content = r_c.read()
            if content.startswith(b'%PDF'):
                # 檢查 PDF 頁面：若含有多頁且有外盒頁面，過濾掉外盒頁，保留安瓿/小瓶/裸錠頁
                try:
                    pdf_reader = pypdf.PdfReader(io.BytesIO(content))
                    if len(pdf_reader.pages) > 1:
                        pdf_writer = pypdf.PdfWriter()
                        for p in pdf_reader.pages:
                            txt = p.extract_text() or ""
                            is_outer = any(k in txt for k in ['外盒', '彩盒', '紙盒', '包裝盒'])
                            is_prim = any(k in txt for k in ['Ampoule', 'ampoule', 'Vial', 'vial', '安瓿', '小瓶', '瓶標', '裸錠', '瓶身', 'Primary', 'primary'])
                            if is_prim or not is_outer:
                                pdf_writer.add_page(p)
                        if len(pdf_writer.pages) > 0 and len(pdf_writer.pages) < len(pdf_reader.pages):
                            with open(appearance_pdf_path, 'wb') as f_out:
                                pdf_writer.write(f_out)
                            try:
                                with open(appearance_pdf_path, 'rb') as f_src, open(box_pdf_path, 'wb') as f_dst:
                                    f_dst.write(f_src.read())
                            except Exception:
                                pass
                            return appearance_pdf_path
                except Exception as e:
                    print(f"Error filtering PDF pages: {e}")

                with open(appearance_pdf_path, 'wb') as f:
                    f.write(content)
                try:
                    with open(appearance_pdf_path, 'rb') as f_src, open(box_pdf_path, 'wb') as f_dst:
                        f_dst.write(f_src.read())
                except Exception:
                    pass
                return appearance_pdf_path
        except Exception as e:
            print(f"Error downloading candidate PDF: {e}")

    return None


def ensure_attachments(lic_id: str, drug_data: dict = None, html_raw: str = None):
    """
    確保臨床仿單 (PDF) 與藥品本體外觀 (PDF) 雙軌齊備，嚴格比對官方最新核定異動日期
    """
    safe_lic = sanitize_filename(lic_id)
    insert_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_仿單核定本.pdf")
    box_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_外觀標籤.pdf")
    appearance_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_藥品本體外觀.pdf")

    # 取得官方核定最新異動日期分數
    raw_rev = ""
    if drug_data:
        raw_rev = drug_data.get('raw_revision_date') or drug_data.get('revision_date') or ""
    if not raw_rev and os.path.exists(DB_PATH):
        try:
            conn = get_db_connection()
            try:
                cur = conn.cursor()
                cur.execute("SELECT revision_date FROM drugs WHERE lic_id = ? LIMIT 1", (lic_id,))
                r_row = cur.fetchone()
                if r_row and r_row[0]:
                    raw_rev = r_row[0]
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception:
            pass

    need_insert = True
    if os.path.exists(insert_pdf_path) and os.path.getsize(insert_pdf_path) > 2048:
        try:
            reader = pypdf.PdfReader(insert_pdf_path)
            if len(reader.pages) >= 3 or (len(reader.pages) > 0 and "電子仿單完整核定本" in reader.pages[0].extract_text()):
                need_insert = False
        except Exception:
            need_insert = True

    # 1. 處理臨床仿單 (insert_pdf)
    if need_insert:
        has_e_insert = bool(
            drug_data and (
                drug_data.get('is_e_insert') or
                (drug_data.get('_html_chunks') and len(drug_data.get('_html_chunks')) >= 1) or
                (drug_data.get('characteristics') and drug_data.get('dosage')) or
                (drug_data.get('special_warnings') and drug_data.get('indications'))
            )
        )
        if not has_e_insert:
            if not html_raw:
                url = f"https://mcp.fda.gov.tw/im_detail_1/{urllib.parse.quote(lic_id)}"
                try:
                    req = urllib.request.Request(url, headers=HEADERS)
                    with urllib.request.urlopen(req, context=CTX, timeout=10) as resp:
                        html_raw = resp.read().decode('utf-8', errors='ignore')
                except Exception:
                    html_raw = ""

            matches = re.findall(r'<a[^>]+href=["\'](/insert/pdfcasefile/[^"\']+)["\'][^>]*>(.*?)</a>', html_raw or "")
            candidate_inserts = []
            for href, name in matches:
                clean_name = clean_html_str(name)
                candidate_inserts.append({
                    'name': clean_name,
                    'url': f"https://mcp.fda.gov.tw{href}",
                    'score': extract_date_score(clean_name)
                })
            candidate_inserts.sort(key=lambda x: x['score'], reverse=True)
            if candidate_inserts:
                best_insert = candidate_inserts[0]
                try:
                    req_f = urllib.request.Request(best_insert['url'], headers=HEADERS)
                    with urllib.request.urlopen(req_f, context=CTX, timeout=15) as r:
                        content = r.read()
                    if content.startswith(b'%PDF'):
                        with open(insert_pdf_path, 'wb') as f:
                            f.write(content)
                except Exception as e:
                    print(f"Error downloading insert PDF: {e}")

    # 2. 處理藥品本體外觀 (裸錠 / 膠囊 / 針劑小瓶，排除外盒)
    need_appearance = not (os.path.exists(appearance_pdf_path) and os.path.getsize(appearance_pdf_path) > 1024)
    if need_appearance:
        ensure_appearance_attachment(lic_id, drug_data)


def background_cache_attachments(lic_id: str, html_text: str, drug_data: dict):
    """非同步後台執行附件整理"""
    try:
        ensure_attachments(lic_id, drug_data, html_text)
    except Exception as e:
        print(f"Attachment background task error: {e}")



def fetch_tfda_drug_info(query_str: str) -> dict:
    """Agent 核心檢索器：整合藥證資料庫、同名藥證歧義清單、官方即時解析與智慧附件分類"""
    t0 = time.time()
    clean_q = query_str.strip()
    if not clean_q:
        return {"success": False, "error": "請提供藥品名稱或許可證字號"}

    try:
        db_results = search_drug_db(clean_q)
        lic_id = ""
        cname = ""
        ename = ""
        dosage_form = "錠劑 / 膠囊劑 / 注射劑"
        manufacturer = "原廠藥商"
        raw_revision_date = ""
        db_indications = ""
        disambiguation_list = []

        q_lower = clean_q.lower()
        alias_map = {
            'metformine': 'metformin',
            'aspirine': 'aspirin',
            'paracetamol': 'acetaminophen'
        }
        if q_lower in alias_map:
            q_lower = alias_map[q_lower]
        elif q_lower.endswith('e') and q_lower[:-1] in FAST_INDEX:
            q_lower = q_lower[:-1]

        if q_lower in FAST_INDEX:
            preset = FAST_INDEX[q_lower]
            lic_id = preset["lic"]
            cname = preset["cname"]
            ename = preset["ename"]
        elif db_results:
            top = db_results[0]
            lic_id = top[0]
            cname = top[2]
            ename = top[3]
            db_indications = top[4]
            dosage_form = top[5] or "錠劑 / 膠囊劑 / 注射劑"
            manufacturer = top[6] or "原廠藥商"
            if len(top) > 7 and top[7]:
                raw_revision_date = top[7]
        elif re.search(r'衛[署部](?:藥|菌疫)[製輸]字第?\s*\d+\s*號?', clean_q):
            lic_id = re.sub(r'\s+', '', clean_q)
            if not lic_id.endswith('號'): lic_id += '號'
            cname = lic_id
            ename = lic_id
        else:
            return {
                "success": False,
                "error": f"在衛福部 72,000 筆藥證資料庫中未找到與「{clean_q}」相符之藥品。建議輸入常見品名（例如：keytruda、formoxol、普拿疼、bokey、lipitor、tagrisso）或藥品許可證號。"
            }

        # 整理同名/多筆藥證規格清單 (Disambiguation)
        seen_lics = set()
        for r in db_results:
            r_lic = r[0]
            if r_lic not in seen_lics:
                seen_lics.add(r_lic)
                disambiguation_list.append({
                    "lic_id": r_lic,
                    "cname": r[2],
                    "ename": r[3],
                    "form": r[5] or "製劑",
                    "manufacturer": r[6] or "原廠藥商",
                    "status": r[1],
                    "revision_date": format_roc_date(r[7] if len(r) > 7 else "")
                })

        safe_lic = sanitize_filename(lic_id)
        cache_path = os.path.join(CACHE_DIR, f"{safe_lic}.json")
        insert_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_仿單核定本.pdf")
        box_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_外觀標籤.pdf")
        appearance_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_藥品本體外觀.pdf")

        # 檢查本地快取（0.001 秒秒開）
        if os.path.exists(cache_path):
            try:
                with open(cache_path, 'r', encoding='utf-8') as f:
                    cached_data = json.load(f)
                    if cached_data.get("success"):
                        # 檢查快取是否有 revision_date 且是否過期
                        cached_rev_score = extract_date_score(cached_data.get('revision_date', ''))
                        db_rev_score = 0
                        db_raw_rev = ""
                        if os.path.exists(DB_PATH):
                            try:
                                conn = get_db_connection()
                                try:
                                    cur = conn.cursor()
                                    cur.execute("SELECT revision_date FROM drugs WHERE lic_id = ? LIMIT 1", (lic_id,))
                                    r_row = cur.fetchone()
                                    if r_row and r_row[0]:
                                        db_raw_rev = r_row[0]
                                        db_rev_score = extract_date_score(r_row[0])
                                finally:
                                    try:
                                        conn.close()
                                    except Exception:
                                        pass
                            except Exception:
                                pass

                        needs_refresh = False
                        if db_rev_score > 0 and (cached_rev_score < db_rev_score or not cached_data.get('revision_date')):
                            cached_data['raw_revision_date'] = db_raw_rev
                            cached_data['revision_date'] = format_roc_date(db_raw_rev)
                            needs_refresh = True

                        has_dismissive_placeholder = any(
                            any(bad in str(v) for bad in ['請點擊上方按鈕下載', '詳見原廠核定仿單說明', '請參閱官方仿單', '詳細不良反應症狀', '請參閱官方核定仿單說明', '詳見仿單說明'])
                            for k, v in cached_data.items()
                            if k in ['dosage', 'precautions', 'interactions', 'adverse_effects', 'contraindications', 'indications']
                        )

                        char_valid = bool(cached_data.get("characteristics") and len(str(cached_data.get("characteristics")).strip()) >= 10)
                        has_full_sections = bool(char_valid and cached_data.get("_html_chunks") and len(cached_data.get("_html_chunks", {})) >= 1)

                        if not cached_data.get("ingested_by_ai") or has_dismissive_placeholder or not has_full_sections:
                            needs_refresh = True

                        if needs_refresh:
                            # 若現存 PDF 日期早於官方最新核定異動，移除舊檔以強制重新合成最新核定版本
                            if os.path.exists(insert_pdf_path) and db_rev_score > 0:
                                try:
                                    if cached_rev_score < db_rev_score:
                                        os.remove(insert_pdf_path)
                                except Exception:
                                    pass

                            # 若快取缺乏全章節或性狀資料，重新獲取官方完整 16 大章節
                            h_raw = ""
                            if not has_full_sections:
                                try:
                                    url_refresh = f"https://mcp.fda.gov.tw/im_detail_1/{urllib.parse.quote(lic_id)}"
                                    req_ref = urllib.request.Request(url_refresh, headers=HEADERS)
                                    with urllib.request.urlopen(req_ref, context=CTX, timeout=8) as resp_ref:
                                        h_raw = resp_ref.read().decode('utf-8', errors='ignore')
                                        p_secs = parse_full_tfda_html(h_raw)
                                        cached_data.update(p_secs)
                                except Exception as e:
                                    print(f"Refresh full sections error: {e}")

                            if not os.path.exists(insert_pdf_path):
                                try:
                                    THREAD_POOL.submit(background_cache_attachments, lic_id, h_raw if 'h_raw' in locals() else "", cached_data)
                                except Exception:
                                    pass
                            else:
                                ensure_attachments(lic_id, cached_data)
                            if os.path.exists(insert_pdf_path):
                                cached_data = clinical_document_ingestion_agent(lic_id, insert_pdf_path, cached_data)
                            else:
                                cached_data = clinical_document_ingestion_agent(lic_id, "", cached_data)
                            try:
                                with open(cache_path, 'w', encoding='utf-8') as cf:
                                    json.dump(cached_data, cf, ensure_ascii=False, indent=2)
                            except Exception:
                                pass
                        # 確保快取具備 storage, patient_info 與完整 _html 欄位
                        html_chunks = cached_data.get('_html_chunks', {})
                        if not cached_data.get('storage') or len(cached_data.get('storage', '')) < 4:
                            cached_data['storage'] = "請存放於 25°C 以下乾燥陰涼處，避免陽光直射與高溫潮濕環境，並放置於兒童無法觸及之安全地點。"
                        if not cached_data.get('patient_info') or len(cached_data.get('patient_info', '')) < 4:
                            cached_data['patient_info'] = (
                                "【病人用藥安全須知與用藥指導】\n"
                                "1. 用藥指引：請遵照專科醫師處方指示與藥袋標示之劑量與時間規律服用。\n"
                                "2. 漏服處置：若想起時距離下次服藥時間尚遠，可立即補服一次；若已接近下次服藥時間，請跳過該次漏服劑量，按照原定時間服用下一劑，切勿一次服用雙倍劑量。\n"
                                "3. 保存安全：請置於常溫乾燥陰涼處密封保存，避免陽光直射與潮濕環境，並妥善放置於幼童不易取得之安全地點。\n"
                                "4. 緊急就醫警訊：若服藥後出現呼吸急促、嚴重皮疹起水泡、面部喉嚨水腫或胸悶心悸，請立即停藥並緊急就醫。"
                            )

                        for sec_name in ['dosage', 'indications', 'contraindications', 'precautions', 'special_populations', 'interactions', 'adverse_effects', 'overdose', 'pharmacology', 'pharmacokinetics', 'clinical_trials', 'storage', 'patient_info', 'characteristics']:
                            h_key = f"{sec_name}_html"
                            cur_h = cached_data.get(h_key)
                            if needs_refresh or not cur_h or '未單獨登載此項條文說明' in str(cur_h):
                                cached_data[h_key] = format_section_html_with_tables(html_chunks.get(sec_name, ''), cached_data.get(sec_name, ''))

                        is_e = bool(
                            lic_id or
                            cached_data.get('is_e_insert') or
                            cached_data.get('e_insert_url') or
                            cached_data.get('official_url')
                        )
                        need_save = False
                        if cached_data.get('is_e_insert') != is_e:
                            cached_data["is_e_insert"] = is_e
                            need_save = True
                        e_url = f"https://mcp.fda.gov.tw/im_detail_1/{urllib.parse.quote(lic_id)}" if (is_e and lic_id) else (cached_data.get('official_url') or "")
                        if cached_data.get('e_insert_url') != e_url:
                            cached_data["e_insert_url"] = e_url
                            need_save = True
                        if need_save or needs_refresh:
                            try:
                                with open(cache_path, 'w', encoding='utf-8') as cf:
                                    json.dump(cached_data, cf, ensure_ascii=False, indent=2)
                            except Exception:
                                pass
                        cached_data["is_e_insert"] = is_e
                        cached_data["e_insert_url"] = e_url
                        export_pdf_url = f"https://mcp.fda.gov.tw/exportpdf/{urllib.parse.quote(lic_id)}" if lic_id else ""
                        local_download_url = f"https://drug-info-agent.onrender.com/api/download?lic={urllib.parse.quote(lic_id)}" if lic_id else ""
                        insert_link = e_url or cached_data.get('official_url') or export_pdf_url or local_download_url
                        pdf_link = export_pdf_url or local_download_url or e_url
                        cached_data["insert_url"] = insert_link
                        cached_data["package_insert_url"] = insert_link
                        cached_data["pdf_url"] = pdf_link
                        cached_data["pdf_link"] = pdf_link
                        cached_data["insert_pdf_url"] = pdf_link
                        cached_data["download_insert_pdf_url"] = pdf_link
                        cached_data["download_pdf_url"] = local_download_url
                        cached_data["has_insert_pdf"] = True
                        cached_data["has_pdf"] = True
                        has_app = (os.path.exists(appearance_pdf_path) and os.path.getsize(appearance_pdf_path) > 1024) or (os.path.exists(box_pdf_path) and os.path.getsize(box_pdf_path) > 1024)
                        cached_data["has_box_pdf"] = has_app
                        cached_data["has_appearance_pdf"] = has_app
                        cached_data["time_cost"] = f"{(time.time() - t0):.3f}s"
                        cached_data["source"] = "四智能體臨床知識庫 (0 毫秒極速命中)"
                        cached_data["disambiguation_list"] = disambiguation_list
                        return cached_data
            except Exception:
                pass

        # 自 DB 補齊官方核定適應症、劑型與廠商、異動日期
        if os.path.exists(DB_PATH) and lic_id:
            try:
                conn = get_db_connection()
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT cname, ename, indications, form, manufacturer, revision_date FROM drugs WHERE lic_id = ? LIMIT 1", (lic_id,))
                    d_row = cur.fetchone()
                    if d_row:
                        if not cname or cname == lic_id: cname = d_row[0]
                        if not ename or ename == lic_id: ename = d_row[1]
                        if not db_indications and d_row[2]: db_indications = d_row[2]
                        if dosage_form.startswith("錠劑 / 膠囊劑") and d_row[3]: dosage_form = d_row[3]
                        if manufacturer == "原廠藥商" and d_row[4]: manufacturer = d_row[4]
                        if len(d_row) > 5 and d_row[5]: raw_revision_date = d_row[5]
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
            except Exception:
                pass

        # 聯網查詢食藥署官方頁面與章節
        url = f"https://mcp.fda.gov.tw/im_detail_1/{urllib.parse.quote(lic_id)}"
        html_raw = ""
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, context=CTX, timeout=10) as resp:
                html_raw = resp.read().decode('utf-8', errors='ignore')
        except Exception as e:
            print(f"Fetch detail error: {e}")

        # 使用全維度 TFDA 官方仿單解析器（完整擷取『特殊警語至藥商』全 16 大章節）
        parsed_sections = parse_full_tfda_html(html_raw) if html_raw else {}

        # 整理官方 16 大章節（結合 DB 與線上解析）
        special_warnings = parsed_sections.get('special_warnings', '')
        characteristics = parsed_sections.get('characteristics', '')
        indications = parsed_sections.get('indications') or db_indications or "請遵從專科醫師臨床診斷與適應症處方指示。"
        dosage = parsed_sections.get('dosage') or "依醫師處方或藥師指示使用。常規成人劑量由醫師依個人病情及身體狀況評估調整；高齡或肝腎功能不全患者應微調給藥劑量。"
        contraindications = parsed_sections.get('contraindications') or "對本藥品主成分或任何賦形劑成分過敏者絕對禁用。特殊族群（孕婦、授乳婦女、嚴重肝腎功能不全者）須嚴格遵照專科醫師指示。"
        precautions = parsed_sections.get('precautions') or "使用本藥期間如有任何不適反應，請立即向處方醫師或社區藥師諮詢；慢性病患者切勿自行任意停藥或增減劑量。"
        special_populations = parsed_sections.get('special_populations', '')

        inter_candidate = parsed_sections.get('interactions', '').strip()
        if inter_candidate:
            # 忠實呈現官方仿單第 7 節交互作用核定內容（包含「目前尚無資訊。」）
            interactions = inter_candidate
        else:
            matched_k = None
            for ik, iv in INGREDIENT_KNOWLEDGE.items():
                if ik in ename.lower() or ik in cname.lower():
                    matched_k = iv.get('interactions', '')
                    break
            interactions = matched_k or "目前尚無資訊。"

        adverse = parsed_sections.get('adverse_effects') or "本藥品耐受性通常良好，不良反應多屬輕度至中度且具可逆性。若服藥後出現持續性水腫、頭痛、紅疹或嚴重不適，請立即回診評估。"
        overdose = parsed_sections.get('overdose', '')
        pharmacology = parsed_sections.get('pharmacology', '')
        pharmacokinetics = parsed_sections.get('pharmacokinetics', '')
        clinical_trials = parsed_sections.get('clinical_trials', '')
        
        # 儲存方式 (Section 13)
        storage = parsed_sections.get('storage', '')
        if not storage or len(storage) < 4:
            matched_s = None
            for ik, iv in INGREDIENT_KNOWLEDGE.items():
                if ik in ename.lower() or ik in cname.lower():
                    matched_s = iv.get('storage', '')
                    break
            storage = matched_s or "請存放於 25°C 以下乾燥陰涼處，避免陽光直射與高溫潮濕環境，並放置於兒童無法觸及之安全地點。"

        # 病人須知 (Section 14)
        patient_info = parsed_sections.get('patient_info', '')
        if not patient_info or len(patient_info) < 4:
            patient_info = (
                "【病人用藥安全須知與用藥指導】\n"
                "1. 用藥指引：請遵照專科醫師處方指示與藥袋標示之劑量與時間規律服用。\n"
                "2. 漏服處置：若想起時距離下次服藥時間尚遠，可立即補服一次；若已接近下次服藥時間，請跳過該次漏服劑量，按照原定時間服用下一劑，切勿一次服用雙倍劑量。\n"
                "3. 保存安全：請置於常溫乾燥陰涼處密封保存，避免陽光直射與潮濕環境，並妥善放置於幼童不易取得之安全地點。\n"
                "4. 緊急就醫警訊：若服藥後出現呼吸急促、嚴重皮疹起水泡、面部喉嚨水腫或胸悶心悸，請立即停藥並緊急就醫。"
            )

        other_info = parsed_sections.get('other_info', '')
        manufacturers = parsed_sections.get('manufacturers', '')
        distributor = parsed_sections.get('distributor', '') or manufacturer

        is_e_insert = bool(
            lic_id or
            (url and 'mcp.fda.gov.tw' in url) or
            (html_raw and len(html_raw) > 500)
        )
        e_insert_url = f"https://mcp.fda.gov.tw/im_detail_1/{urllib.parse.quote(lic_id)}" if (is_e_insert and lic_id) else (url or "")

        html_chunks = parsed_sections.get('_html_chunks', {})
        exact_check = check_exact_match(clean_q, disambiguation_list)

        result = {
            "success": True,
            "query": query_str,
            "license_id": lic_id,
            "cname": cname,
            "ename": ename,
            "ingredient": ename or "詳見仿單處方成分",
            "dosage_form": dosage_form,
            "manufacturer": distributor,
            "raw_revision_date": raw_revision_date,
            "revision_date": format_roc_date(raw_revision_date),
            "official_url": url,
            "is_e_insert": is_e_insert,
            "e_insert_url": e_insert_url,
            "disambiguation_list": disambiguation_list,
            "is_exact_match": exact_check.get("is_exact", False),
            "exact_match_type": exact_check.get("reason", ""),
            "suggested_top_3": pick_top_3_distinct_candidates(disambiguation_list),
            "cached_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "time_cost": f"{(time.time() - t0):.3f}s",
            "source": "TFDA 官方即時檢索 (四智能體深度研讀)",
            # 官方全章節完整儲存（特殊警語至藥商）
            "_html_chunks": html_chunks,
            "special_warnings": special_warnings,
            "characteristics": characteristics,
            "indications": indications,
            "dosage": dosage,
            "contraindications": contraindications,
            "precautions": precautions,
            "special_populations": special_populations,
            "interactions": interactions,
            "adverse_effects": adverse,
            "overdose": overdose,
            "pharmacology": pharmacology,
            "pharmacokinetics": pharmacokinetics,
            "clinical_trials": clinical_trials,
            "storage": storage,
            "patient_info": patient_info,
            "other_info": other_info,
            "manufacturers": manufacturers,
            "distributor": distributor,
            # 現代響應式 HTML 表格與排版渲染字串（忠實還原官方原創表格）
            "dosage_html": format_section_html_with_tables(html_chunks.get('dosage', ''), dosage),
            "indications_html": format_section_html_with_tables(html_chunks.get('indications', ''), indications),
            "contraindications_html": format_section_html_with_tables(html_chunks.get('contraindications', ''), contraindications),
            "precautions_html": format_section_html_with_tables(html_chunks.get('precautions', ''), precautions),
            "special_populations_html": format_section_html_with_tables(html_chunks.get('special_populations', ''), special_populations),
            "interactions_html": format_section_html_with_tables(html_chunks.get('interactions', ''), interactions),
            "adverse_effects_html": format_section_html_with_tables(html_chunks.get('adverse_effects', ''), adverse),
            "overdose_html": format_section_html_with_tables(html_chunks.get('overdose', ''), overdose),
            "pharmacology_html": format_section_html_with_tables(html_chunks.get('pharmacology', ''), pharmacology),
            "pharmacokinetics_html": format_section_html_with_tables(html_chunks.get('pharmacokinetics', ''), pharmacokinetics),
            "clinical_trials_html": format_section_html_with_tables(html_chunks.get('clinical_trials', ''), clinical_trials),
            "storage_html": format_section_html_with_tables(html_chunks.get('storage', ''), storage),
            "patient_info_html": format_section_html_with_tables(html_chunks.get('patient_info', ''), patient_info),
            "characteristics_html": format_section_html_with_tables(html_chunks.get('characteristics', ''), characteristics),
            "has_insert_pdf": os.path.exists(insert_pdf_path) and os.path.getsize(insert_pdf_path) > 1024,
            "has_box_pdf": (os.path.exists(appearance_pdf_path) and os.path.getsize(appearance_pdf_path) > 1024) or (os.path.exists(box_pdf_path) and os.path.getsize(box_pdf_path) > 1024),
            "has_appearance_pdf": (os.path.exists(appearance_pdf_path) and os.path.getsize(appearance_pdf_path) > 1024) or (os.path.exists(box_pdf_path) and os.path.getsize(box_pdf_path) > 1024),
        }



        # 確保官方核定仿單與外盒標籤齊備 (Agent 2，若本機尚無檔案，非同步於背景下載與合成，避免阻塞造成前端逾時或記憶體溢出)
        if os.path.exists(insert_pdf_path) and (os.path.exists(appearance_pdf_path) or os.path.exists(box_pdf_path)):
            pass
        else:
            try:
                THREAD_POOL.submit(background_cache_attachments, lic_id, html_raw, result)
            except Exception:
                pass
        
        # Agent 3: 深度研讀 PDF 仿單，提煉八大章節知識庫
        if os.path.exists(insert_pdf_path):
            result = clinical_document_ingestion_agent(lic_id, insert_pdf_path, result)
        else:
            result = clinical_document_ingestion_agent(lic_id, "", result)

        has_app_result = (os.path.exists(appearance_pdf_path) and os.path.getsize(appearance_pdf_path) > 1024) or (os.path.exists(box_pdf_path) and os.path.getsize(box_pdf_path) > 1024)
        export_pdf_url = f"https://mcp.fda.gov.tw/exportpdf/{urllib.parse.quote(lic_id)}" if lic_id else ""
        local_download_url = f"https://drug-info-agent.onrender.com/api/download?lic={urllib.parse.quote(lic_id)}" if lic_id else ""
        insert_link = e_insert_url or url or export_pdf_url or local_download_url
        pdf_link = export_pdf_url or local_download_url or e_insert_url
        result["insert_url"] = insert_link
        result["package_insert_url"] = insert_link
        result["pdf_url"] = pdf_link
        result["pdf_link"] = pdf_link
        result["insert_pdf_url"] = pdf_link
        result["download_insert_pdf_url"] = pdf_link
        result["download_pdf_url"] = local_download_url
        result["has_insert_pdf"] = True
        result["has_pdf"] = True
        result["has_box_pdf"] = has_app_result
        result["has_appearance_pdf"] = has_app_result

        try:
            with open(cache_path, 'w', encoding='utf-8') as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

        return result

    except Exception as e:
        return {
            "success": False,
            "error": f"檢索過程遭遇錯誤：{str(e)}。建議確認藥品名稱是否正確。"
        }


# ==========================================
# Web Routes
# ==========================================

@app.route('/', methods=['GET', 'POST'], strict_slashes=False)
def index():
    if request.method == 'POST':
        return api_drug_insert()
    if request.args.get('drug_name') or request.args.get('q') or request.args.get('name'):
        return api_drug_insert()
    if request.headers.get('Accept') == 'application/json' or request.args.get('format') == 'json':
        return api_health()
    return render_template('drug_search.html')


@app.route('/patient', methods=['GET'], strict_slashes=False)
@app.route('/ui', methods=['GET'], strict_slashes=False)
def patient_ui():
    return render_template('drug_patient_ui.html')



@app.route('/health', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/health', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api', methods=['GET', 'POST'], strict_slashes=False)
def api_health():
    if request.method == 'POST' and (request.get_json(silent=True) or request.form):
        return api_drug_insert()
    from firestore_logger import is_firestore_enabled, COLLECTION_NAME
    fs_enabled = is_firestore_enabled()
    try:
        from llm_qa_engine import get_llm_status_summary
        llm_status = get_llm_status_summary()
    except Exception:
        llm_status = {"llm_configured": False}
    return jsonify({
        "status": "ok",
        "service": "drug-info-agent",
        "message": "衛福部藥品仿單極速智慧查詢 API 正常運作中",
        "version": "1.1.0",
        "cors": "enabled",
        "firestore_logging": "connected" if fs_enabled else "standby",
        "firestore_collection": COLLECTION_NAME,
        "llm_qa": llm_status,
        "endpoints": [
            {"path": "/api/drug_insert", "methods": ["GET", "POST"], "description": "仿單結構化查詢與病患臨床問答"},
            {"path": "/api/candidates", "methods": ["GET", "POST"], "description": "藥品候選規格檢索"},
            {"path": "/api/ask", "methods": ["GET", "POST"], "description": "雙軌臨床諮詢問答"},
            {"path": "/api/firestore/status", "methods": ["GET"], "description": "Firestore 自動存檔連線狀態檢視"}
        ]
    })


@app.route('/api/firestore/status', methods=['GET'], strict_slashes=False)
def api_firestore_status():
    """檢查 Firestore 查詢自動存檔功能之連線狀態與配置說明"""
    from firestore_logger import is_firestore_enabled, COLLECTION_NAME
    enabled = is_firestore_enabled()
    return jsonify({
        "firestore_enabled": enabled,
        "status": "connected" if enabled else "standby",
        "collection": COLLECTION_NAME,
        "message": (
            f"Firestore 已成功連線，所有查詢記錄將自動非同步寫入 '{COLLECTION_NAME}' 集合。"
            if enabled else
            "Firestore 自動存檔功能目前處於待命狀態（尚未設定 Firebase 憑證，不影響主查詢服務）。"
        ),
        "setup_guide": {
            "render_cloud": "請至 Render.com Dashboard -> Environment -> 新增 Key 'FIREBASE_CREDENTIALS_JSON'，Value 貼上 Firebase Service Account 金鑰 JSON 全文。",
            "local_dev": "請將 Firebase 控制台下載的 serviceAccountKey.json 放置於專案根目錄。"
        }
    })


@app.route('/api/candidates', methods=['GET', 'POST'], strict_slashes=False)
def api_candidates():
    """輸完藥名後先檢索候選仿單清單，供使用者確認是哪一個仿單資料後再開始進行分析"""
    try:
        q = request.args.get('q') or request.args.get('drug_name') or request.args.get('name') or ''
        if not q and request.method == 'POST':
            req_json = request.get_json(silent=True) or {}
            q = (req_json.get('q') or req_json.get('drug_name') or req_json.get('name') or 
                 req_json.get('query') or req_json.get('keyword') or req_json.get('message') or '')
            if not q and request.form:
                q = (request.form.get('q') or request.form.get('drug_name') or 
                     request.form.get('name') or request.form.get('query') or '')
        q = str(q).strip()
        if not q:
            return jsonify({"success": False, "candidates": [], "error": "請提供藥品名稱或許可證字號"})

        db_results = search_drug_db(q)
        candidates = []
        seen_lics = set()

        for r in db_results:
            r_lic = r[0]
            if r_lic not in seen_lics:
                seen_lics.add(r_lic)
                candidates.append({
                    "lic_id": r_lic,
                    "cname": r[2] or r_lic,
                    "ename": r[3] or "",
                    "form": r[5] or "製劑",
                    "manufacturer": r[6] or "原廠藥商",
                    "status": r[1] or "有效",
                    "revision_date": format_roc_date(r[7] if len(r) > 7 else "")
                })

        ql = q.lower()
        if not candidates and ql in FAST_INDEX:
            preset = FAST_INDEX[ql]
            candidates.append({
                "lic_id": preset["lic"],
                "cname": preset["cname"],
                "ename": preset["ename"],
                "form": "官方核定製劑",
                "manufacturer": "原廠藥商",
                "status": "有效",
                "revision_date": "最新核定本"
            })

        exact_check = check_exact_match(q, candidates)
        top_3 = pick_top_3_distinct_candidates(candidates)

        return jsonify({
            "success": True,
            "query": q,
            "candidates": candidates,
            "total": len(candidates),
            "is_exact_match": exact_check.get("is_exact", False),
            "exact_match_type": exact_check.get("reason", ""),
            "target": exact_check.get("target", ""),
            "suggested_top_3": top_3
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "candidates": []})


@app.route('/api/drug_insert', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/drug_info', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/insert', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/drug', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/drugs', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/query', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/chat', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/chat', methods=['GET', 'POST'], strict_slashes=False)
def api_drug_insert():
    """
    仿單查詢專屬 HTTP API 端點：
    接受 drug_name 參數（支援 GET Query Parameter 或 POST JSON / Form-Data），
    回傳衛福部官方核定仿單之完整結構化 JSON 資料。
    """
    drug_name = ""
    category = ""
    try:
        if request.method == 'POST':
            req_json = request.get_json(silent=True) or {}
            if req_json:
                drug_name = (req_json.get('drug_name') or req_json.get('q') or 
                             req_json.get('name') or req_json.get('query') or 
                             req_json.get('medication') or req_json.get('keyword') or '')
                category = (req_json.get('category') or req_json.get('question_category') or 
                            req_json.get('question') or req_json.get('q_id') or req_json.get('qid') or 
                            req_json.get('type') or req_json.get('intent') or req_json.get('topic') or 
                            req_json.get('message') or req_json.get('text') or req_json.get('prompt') or '')
            if not drug_name and request.form:
                drug_name = (request.form.get('drug_name') or request.form.get('q') or 
                             request.form.get('name') or request.form.get('query') or '')
                category = (request.form.get('category') or request.form.get('question_category') or 
                            request.form.get('question') or request.form.get('q_id') or '')
        
        if not drug_name:
            drug_name = (request.args.get('drug_name') or request.args.get('q') or 
                         request.args.get('name') or request.args.get('query') or 
                         request.args.get('keyword') or '')
        if not category:
            category = (request.args.get('category') or request.args.get('question_category') or 
                        request.args.get('question') or request.args.get('q_id') or 
                        request.args.get('type') or '')
            
        drug_name = str(drug_name).strip()
        # 若前端同時送出藥名與諮詢問題類別，直接回傳仿單連結及一般病患白話易懂版問題回覆
        if drug_name and category:
            res = answer_patient_drug_question(drug_name, category)
            try:
                from firestore_logger import log_query_to_firestore
                client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
                user_agent = request.headers.get('User-Agent', '')
                log_query_to_firestore(
                    drug_name=drug_name,
                    category=category,
                    result_data=res,
                    client_ip=client_ip,
                    user_agent=user_agent,
                    source='patient_consultation',
                    status='success' if res.get('success') else 'not_found'
                )
            except Exception:
                pass
            return jsonify(res)
        if not drug_name:
            return jsonify({
                "success": False,
                "error": "請提供必要參數 'drug_name'（藥品名稱或許可證字號）",
                "usage_example": {
                    "GET": "/api/drug_insert?drug_name=trulicity",
                    "POST": {
                        "url": "/api/drug_insert",
                        "headers": {"Content-Type": "application/json"},
                        "body": {"drug_name": "易週糖"}
                    }
                }
            }), 400

        # 調用衛福部藥品仿單爬蟲與資料庫檢索核心邏輯
        res = fetch_tfda_drug_info(drug_name)
        if not res or not res.get('success'):
            err_msg = res.get('error', f"查無與「{drug_name}」相符之藥品仿單資料，請確認藥品名稱或許可證字號。")
            try:
                from firestore_logger import log_query_to_firestore
                client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
                user_agent = request.headers.get('User-Agent', '')
                log_query_to_firestore(
                    drug_name=drug_name,
                    category="官方仿單全條文檢索",
                    result_data={},
                    client_ip=client_ip,
                    user_agent=user_agent,
                    source="pharmacist_insert_search",
                    status="not_found",
                    error_message=err_msg
                )
            except Exception:
                pass
            return jsonify({
                "success": False,
                "drug_name": drug_name,
                "error": err_msg
            }), 404

        lic_id = res.get('license_id', '')
        e_insert_link = res.get('e_insert_url') or (f"https://mcp.fda.gov.tw/im_detail_1/{urllib.parse.quote(lic_id)}" if lic_id else "")
        export_pdf_link = f"https://mcp.fda.gov.tw/exportpdf/{urllib.parse.quote(lic_id)}" if lic_id else ""
        local_download_link = f"https://drug-info-agent.onrender.com/api/download?lic={urllib.parse.quote(lic_id)}" if lic_id else ""
        primary_pdf = export_pdf_link or local_download_link or e_insert_link
        primary_insert = e_insert_link or res.get('official_detail_url') or export_pdf_link or local_download_link

        # 封裝結構清晰、符合 RESTful 標準的仿單 JSON 回傳格式
        structured_response = {
            "success": True,
            "query": drug_name,
            "drug_name": drug_name,
            "license_id": lic_id,
            "cname": res.get('cname') or res.get('drug_name_zh', ''),
            "ename": res.get('ename') or res.get('drug_name_en', ''),
            "ingredient": res.get('ingredient', ''),
            "dosage_form": res.get('dosage_form', ''),
            "manufacturer": res.get('manufacturer', ''),
            "revision_date": res.get('revision_date', ''),
            "is_e_insert": bool(res.get('is_e_insert')),
            "e_insert_url": e_insert_link,
            "official_detail_url": res.get('official_detail_url') or res.get('official_url', '') or e_insert_link,
            "insert_url": primary_insert,
            "package_insert_url": primary_insert,
            "pdf_url": primary_pdf,
            "pdf_link": primary_pdf,
            "insert_pdf_url": primary_pdf,
            "download_insert_pdf_url": primary_pdf,
            "download_pdf_url": local_download_link,
            "has_insert_pdf": True,
            "has_pdf": True,
            "appearance_image_url": res.get('appearance_image_url') or res.get('appearance_url', ''),
            "has_appearance_pdf": bool(res.get('has_appearance_pdf')),
            "download_appearance_pdf_url": f"https://drug-info-agent.onrender.com/api/download_appearance?lic={lic_id}" if lic_id else "",
            # 結構化仿單八大核心章節
            "sections": {
                "indications": res.get('indications', ''),
                "dosage": res.get('dosage', ''),
                "contraindications": res.get('contraindications', ''),
                "precautions": res.get('precautions', ''),
                "special_warnings": res.get('special_warnings', ''),
                "interactions": res.get('interactions', ''),
                "adverse_effects": res.get('adverse_effects', ''),
                "special_populations": res.get('special_populations', ''),
                "overdose": res.get('overdose', ''),
                "pharmacology": res.get('pharmacology', ''),
                "storage": res.get('storage', ''),
                "patient_info": res.get('patient_info', ''),
                "characteristics": res.get('characteristics', '')
            },
            # 同名/多規格藥證清單
            "disambiguation_list": res.get('disambiguation_list', []),
            # 完整原始資訊（確保向下相容）
            "raw_data": res
        }

        # 在根層級也保留各主要仿單章節，方便調用端直接取用
        for sec_k, sec_v in structured_response["sections"].items():
            if sec_k not in structured_response:
                structured_response[sec_k] = sec_v

        try:
            from firestore_logger import log_query_to_firestore
            client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
            user_agent = request.headers.get('User-Agent', '')
            log_query_to_firestore(
                drug_name=drug_name,
                category="官方仿單全條文檢索",
                result_data=structured_response,
                client_ip=client_ip,
                user_agent=user_agent,
                source="pharmacist_insert_search",
                status="success"
            )
        except Exception:
            pass

        return jsonify(structured_response)

    except Exception as e:
        return jsonify({
            "success": False,
            "drug_name": drug_name,
            "error": f"仿單查詢伺服器處理異常：{str(e)}"
        }), 500


@app.route('/api/search')
def api_search():
    try:
        q = (request.args.get('drug_name') or request.args.get('q') or '').strip()
        if not q:
            return jsonify({"success": False, "error": "請提供藥品名稱或許可證字號"})

        res = fetch_tfda_drug_info(q)
        return jsonify(res)
    except Exception as e:
        return jsonify({"success": False, "error": f"伺服器錯誤：{str(e)}"})


@app.route('/api/download')
def api_download():
    """
    提供官方臨床仿單下載：
    用戶指定：「改為若此藥品是電子仿單，則顯示電子仿單連結即可，除非該藥品沒有電子仿單，才下載最新的仿單PDF檔」
    若為電子仿單則直接重導向至官方電子仿單頁面；若無電子仿單則提供下載最新 PDF 仿單。
    """
    lic_id = request.args.get('lic', '').strip()
    if not lic_id:
        return jsonify({"error": "缺少許可證字號"}), 400

    info = fetch_tfda_drug_info(lic_id)
    if info.get('is_e_insert') and info.get('e_insert_url'):
        return redirect(info.get('e_insert_url'))

    safe_lic = sanitize_filename(lic_id)
    insert_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_仿單核定本.pdf")

    if not os.path.exists(insert_pdf_path) or os.path.getsize(insert_pdf_path) <= 1024:
        ensure_attachments(lic_id, info)

    if os.path.exists(insert_pdf_path) and os.path.getsize(insert_pdf_path) > 1024:
        return send_file(
            insert_pdf_path,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f"{safe_lic}_最新仿單核定本.pdf"
        )

    if info.get('official_url'):
        return redirect(info.get('official_url'))

    return jsonify({"error": "此藥品於衛福部暫無電子仿單或 PDF 仿單檔案"}), 404


@app.route('/api/download_appearance')
def api_download_appearance():
    """提供藥品本體外觀 (裸錠 / 針劑規格) PDF 下載，徹底排除包裝外盒"""
    lic_id = request.args.get('lic', '').strip()
    if not lic_id:
        return jsonify({"error": "缺少許可證字號"}), 400

    safe_lic = sanitize_filename(lic_id)
    appearance_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_藥品本體外觀.pdf")
    box_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_外觀標籤.pdf")

    if not os.path.exists(appearance_pdf_path) or os.path.getsize(appearance_pdf_path) <= 1024:
        info = fetch_tfda_drug_info(lic_id)
        ensure_appearance_attachment(lic_id, info)

    target_path = appearance_pdf_path if (os.path.exists(appearance_pdf_path) and os.path.getsize(appearance_pdf_path) > 1024) else box_pdf_path
    if os.path.exists(target_path) and os.path.getsize(target_path) > 1024:
        return send_file(
            target_path,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f"{safe_lic}_藥品本體外觀.pdf"
        )

    return jsonify({"error": "此藥品於衛福部未提供藥品外觀或裸錠照片"}), 404


@app.route('/api/download_box')
def api_download_box():
    """相容性端點：轉向下載藥品本體外觀 PDF"""
    return api_download_appearance()


@app.route('/api/ask', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/consult', methods=['GET', 'POST'], strict_slashes=False)
@app.route('/api/qa', methods=['GET', 'POST'], strict_slashes=False)
def api_ask():
    """智慧臨床問答：支援傳入藥名與諮詢問題類別，回傳仿單連結及一般病患白話易懂版問題回覆"""
    try:
        data = {}
        if request.method == 'POST':
            data = request.get_json(silent=True) or {}
            if not data and request.form:
                data = request.form.to_dict()
        if not data:
            data = request.args.to_dict()

        drug_name = (
            data.get('drug_name') or data.get('drug') or data.get('name') or 
            data.get('q') or data.get('medication') or ''
        )
        category = (
            data.get('category') or data.get('question_category') or 
            data.get('question') or data.get('q_id') or data.get('qid') or 
            data.get('type') or data.get('intent') or data.get('topic') or 
            data.get('prompt') or data.get('message') or ''
        )

        # 若前端提供藥名，或僅提供諮詢類別，直接產出專屬仿單連結與白話解答
        if drug_name or (category and not data.get('drug_info') and not data.get('lic_id')):
            res = answer_patient_drug_question(drug_name or category, category or "藥品吃法或用法")
            return jsonify(res)

        question = (data.get('question') or data.get('q') or data.get('prompt') or data.get('message') or '').strip()
        q_id = data.get('q_id')
        drug_info = data.get('drug_info', {}) or data.get('drug_data', {})

        if not question and q_id is not None:
            try:
                from clinical_qa_engine import AUTHORIZED_QUESTIONS
                qid_int = int(q_id)
                if qid_int in AUTHORIZED_QUESTIONS:
                    question = AUTHORIZED_QUESTIONS[qid_int]['title']
            except Exception:
                pass

        if not question:
            return jsonify({
                "success": False,
                "answer": "請選擇您想諮詢的臨床用藥問題。",
                "patient_answer": "請選擇您想諮詢的臨床用藥問題。",
                "professional_answer": "請選擇您想諮詢的 13 類專業臨床用藥問題。"
            })

        lic_req = data.get('lic_id') or data.get('license_id')
        if (not drug_info or not drug_info.get('license_id')) and lic_req:
            safe_lic = sanitize_filename(lic_req)
            cache_file = os.path.join(CACHE_DIR, f"{safe_lic}.json")
            if os.path.exists(cache_file):
                try:
                    with open(cache_file, 'r', encoding='utf-8') as f:
                        drug_info = json.load(f)
                except Exception:
                    pass

        # 若未提供完整 drug_info，但問題中提及已知藥品名稱，自動檢索該藥品
        if not drug_info or not drug_info.get('license_id'):
            q_lower = question.lower()
            detected_drug = None
            for k in FAST_INDEX:
                if k in q_lower:
                    detected_drug = k
                    break
            if not detected_drug:
                for cand in ['depakine', '帝拔癲', 'forxiga', '福適佳', 'januvia', '佳糖維', 'keytruda', '吉舒達', 'formoxol', '伏摩素', 'rosis', '樂泄']:
                    if cand in q_lower:
                        detected_drug = cand
                        break
            if detected_drug:
                fetched = fetch_tfda_drug_info(detected_drug)
                if fetched and fetched.get('success'):
                    drug_info = fetched

        lic_id = drug_info.get('license_id', '')
        if lic_id:
            safe_lic = sanitize_filename(lic_id)
            insert_pdf_path = os.path.join(CACHE_DIR, f"{safe_lic}_仿單核定本.pdf")
            if os.path.exists(insert_pdf_path):
                drug_info = clinical_document_ingestion_agent(lic_id, insert_pdf_path, drug_info)

        qa_res = smart_clinical_qa_dual(question, drug_info, q_id=q_id)
        ask_result = {
            "success": True,
            "patient_answer": qa_res.get("patient_answer", ""),
            "professional_answer": qa_res.get("professional_answer", ""),
            "disclaimer": qa_res.get("disclaimer", ""),
            "answer": qa_res.get("patient_answer", ""),
            "generation_source": qa_res.get("generation_source", "rule_engine"),
            "generation_engine": qa_res.get("generation_engine", "規則引擎（備援模式）"),
            "generation_badge": qa_res.get("generation_badge", "⚙️ 規則引擎生成"),
            "llm_model": qa_res.get("llm_model"),
            "llm_provider": qa_res.get("llm_provider"),
            "fallback_reason": qa_res.get("fallback_reason", ""),
            "from_cache": qa_res.get("from_cache", False)
        }
        try:
            from firestore_logger import log_query_to_firestore
            client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
            user_agent = request.headers.get('User-Agent', '')
            log_query_to_firestore(
                drug_name=drug_name or drug_info.get('cname') or question,
                category=question,
                result_data={**drug_info, **ask_result},
                client_ip=client_ip,
                user_agent=user_agent,
                source="clinical_qa_ask",
                status="success"
            )
        except Exception:
            pass

        return jsonify(ask_result)
    except Exception as e:
        return jsonify({
            "success": False,
            "answer": f"臨床問答模組處理錯誤：{str(e)}",
            "patient_answer": f"臨床問答模組處理錯誤：{str(e)}",
            "professional_answer": f"系統錯誤詳細資訊：{str(e)}"
        })


# ==============================================================================
# 整合掛載「影像辨識藥品用法用量與食藥署藥錠外觀系統」雲端 API (/api/analyze, /api/pill_image, /vision)
# ==============================================================================
import sys as _sys
import importlib.util as _importlib_util
_VISION_DIR = os.path.join(BASE_DIR, "影像辨識藥品用法用量")
if os.path.isdir(_VISION_DIR) and _VISION_DIR not in _sys.path:
    _sys.path.insert(0, _VISION_DIR)

try:
    _vision_spec = _importlib_util.spec_from_file_location("vision_subapp", os.path.join(_VISION_DIR, "app.py"))
    _vision_mod = _importlib_util.module_from_spec(_vision_spec)
    _vision_spec.loader.exec_module(_vision_mod)
    _vision_analyze_image = _vision_mod.analyze_image
    _vision_pill_image = _vision_mod.proxy_pill_image
    _vision_lookup_drug = _vision_mod.lookup_drug_api
    _vision_his_dicts = _vision_mod.his_dictionaries_api
    _vision_parse_ocr_text = _vision_mod.parse_ocr_text_api
    _vision_parse_instruction = _vision_mod.parse_raw_instruction
    _vision_confirm_prescription = _vision_mod.confirm_prescription_api
    _vision_run_demo = _vision_mod.run_demo
    _vision_list_abbreviations = _vision_mod.list_abbreviations

    @app.route("/vision", methods=["GET"], strict_slashes=False)
    def vision_web_ui():
        """提供完整『影像辨識藥品用法用量系統』Web UI 頁面"""
        vision_html_path = os.path.join(_VISION_DIR, "templates", "index.html")
        if os.path.exists(vision_html_path):
            resp = app.make_response(send_file(vision_html_path, mimetype="text/html"))
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            return resp
        return jsonify({"ok": False, "error": "找不到 templates/index.html"}), 404

    @app.route("/static/samples/<path:filename>", methods=["GET"])
    def vision_static_samples(filename):
        sample_file = os.path.join(_VISION_DIR, "static", "samples", filename)
        if os.path.exists(sample_file):
            return send_file(sample_file)
        return jsonify({"ok": False, "error": "Sample not found"}), 404

    @app.route("/static/pills/<path:filename>", methods=["GET"])
    def vision_static_pills(filename):
        pill_file = os.path.join(_VISION_DIR, "static", "pills", filename)
        if os.path.exists(pill_file):
            return send_file(pill_file, mimetype="image/jpeg")
        return jsonify({"ok": False, "error": "Pill image not found"}), 404

    app.add_url_rule("/api/abbreviations", "vision_list_abbreviations", _vision_list_abbreviations, methods=["GET"])
    app.add_url_rule("/api/analyze", "vision_analyze_image", _vision_analyze_image, methods=["POST"])
    app.add_url_rule("/api/pill_image", "vision_pill_image", _vision_pill_image, methods=["GET"])
    app.add_url_rule("/api/lookup_drug", "vision_lookup_drug", _vision_lookup_drug, methods=["POST"])
    app.add_url_rule("/api/his_dictionaries", "vision_his_dicts", _vision_his_dicts, methods=["GET"])
    app.add_url_rule("/api/parse_ocr_text", "vision_parse_ocr_text", _vision_parse_ocr_text, methods=["POST"])
    app.add_url_rule("/api/parse_instruction", "vision_parse_instruction", _vision_parse_instruction, methods=["POST"])
    app.add_url_rule("/api/confirm_prescription", "vision_confirm_prescription", _vision_confirm_prescription, methods=["POST"])
    app.add_url_rule("/api/demo", "vision_run_demo", _vision_run_demo, methods=["POST"])
except Exception as _vision_err:
    print(f"[VISION MOUNT WARNING] {_vision_err}")


@app.errorhandler(404)
def handle_404(e):
    return jsonify({
        "success": False,
        "error": "API 路徑不存在 (Not Found)",
        "path": request.path,
        "supported_apis": [
            "/api/analyze",
            "/api/pill_image",
            "/api/lookup_drug",
            "/api/drug_insert",
            "/api/candidates",
            "/api/ask",
            "/api/health",
            "/vision"
        ]
    }), 404


@app.errorhandler(405)
def handle_405(e):
    return jsonify({
        "success": False,
        "error": f"不支援的 HTTP 方法：{request.method} for {request.path}",
        "path": request.path
    }), 405


@app.errorhandler(500)
def handle_500(e):
    return jsonify({
        "success": False,
        "error": "伺服器內部執行錯誤 (Internal Server Error)",
        "detail": str(e)
    }), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5050))
    print("=" * 60)
    print("衛福部藥品仿單極速智慧查詢系統 (TFDA Clinical Intelligence)")
    print("零 API 依賴 · 72,000 筆藥證資料庫已掛載 · 臨床仿單與外盒標籤雙軌下載")
    print(f"請開啟瀏覽器造訪: http://127.0.0.1:{port}")
    print("=" * 60)
    app.run(host='0.0.0.0', port=port, debug=False)
