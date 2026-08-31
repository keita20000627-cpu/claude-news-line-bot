#!/usr/bin/env python3
"""
Claude AI ニュース配信 + AI返信 統合アプリ（Render用）
"""

import hashlib
import hmac
import base64
import json
import os
import re
import requests
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from groq import Groq
from flask import Flask, request, abort

# === 設定（環境変数から取得）===
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

BROADCAST_URL = "https://api.line.me/v2/bot/message/broadcast"
REPLY_URL = "https://api.line.me/v2/bot/message/reply"
SEEN_FILE = Path("/tmp/seen_articles.json")
CHECK_INTERVAL = 3600  # 1時間ごと

SYSTEM_PROMPT = (
    "あなたはClaude AIの最新情報を提供するLINE公式アカウント「Claudeニュース」のアシスタントです。"
    "ユーザーからのメッセージに日本語で丁寧に返答してください。"
    "Claude AIやAnthropicに関する質問には詳しく答え、それ以外の質問にも親切に対応してください。"
    "返答は簡潔にまとめ、長くなりすぎないようにしてください。"
)

groq_client = Groq(api_key=GROQ_API_KEY)
app = Flask(__name__)

CATEGORIES = ["Product", "Announcement", "Announcements", "Research", "News", "Policy", "Safety"]
MONTHS = ["January","February","March","April","May","June",
          "July","August","September","October","November","December"]


def load_seen() -> set:
    if SEEN_FILE.exists():
        return set(json.loads(SEEN_FILE.read_text()))
    return set()

def save_seen(seen: set):
    SEEN_FILE.write_text(json.dumps(list(seen)))

def clean_title(raw: str) -> str:
    text = raw.strip()
    for cat in CATEGORIES:
        text = text.replace(cat, " ")
    text = re.sub(r'(' + '|'.join(MONTHS) + r')\s+\d{1,2},?\s+\d{4}', '', text)
    return re.sub(r'\s+', ' ', text).strip()

def translate(text: str) -> str:
    try:
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=ja&dt=t&q={quote(text)}"
        res = requests.get(url, timeout=10)
        return "".join(part[0] for part in res.json()[0] if part[0])
    except:
        return text

def fetch_articles() -> list:
    try:
        res = requests.get("https://www.anthropic.com/news", headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(res.text, "html.parser")
        articles = []
        for a in soup.select("a[href*='/news/']")[:10]:
            raw_title = a.get_text(strip=True)
            href = a.get("href", "")
            if raw_title and href and len(raw_title) > 5:
                title = clean_title(raw_title)
                if not title:
                    continue
                url = f"https://www.anthropic.com{href}" if href.startswith("/") else href
                entry = {"title": title, "url": url}
                if entry not in articles:
                    articles.append(entry)
        return articles[:5]
    except Exception as e:
        print(f"ニュース取得エラー: {e}")
        return []

def send_broadcast(message: str):
    headers = {"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}", "Content-Type": "application/json"}
    res = requests.post(BROADCAST_URL, headers=headers, json={"messages": [{"type": "text", "text": message}]})
    print(f"配信結果: {res.status_code}")

def news_loop():
    print("📰 ニュース監視スタート（1時間ごと）")
    while True:
        try:
            seen = load_seen()
            articles = fetch_articles()
            new_articles = [a for a in articles if a["url"] not in seen]
            if new_articles:
                for article in new_articles:
                    title_ja = translate(article["title"])
                    now = datetime.now().strftime("%Y年%m月%d日 %H:%M")
                    message = f"🆕【Claude AI 新着ニュース】\n{now}\n\n📌 {title_ja}\n\n🔗 {article['url']}"
                    print(f"送信: {title_ja}")
                    send_broadcast(message)
                    seen.add(article["url"])
                    save_seen(seen)
                    time.sleep(1)
            else:
                print(f"[{datetime.now().strftime('%H:%M')}] 新着なし")
        except Exception as e:
            print(f"エラー: {e}")
        time.sleep(CHECK_INTERVAL)

def verify_signature(body: bytes, signature: str) -> bool:
    hash_ = hmac.new(LINE_CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(hash_).decode(), signature)

def reply_message(reply_token: str, text: str):
    headers = {"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}", "Content-Type": "application/json"}
    res = requests.post(REPLY_URL, headers=headers, json={"replyToken": reply_token, "messages": [{"type": "text", "text": text}]})
    print(f"返信結果: {res.status_code}")

def ask_groq(user_message: str) -> str:
    try:
        response = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_message}],
            max_tokens=500
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        print(f"Groqエラー: {e}")
        return "申し訳ありません、現在応答できません。"

@app.route("/webhook", methods=["POST"])
def webhook():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data()
    if not verify_signature(body, signature):
        abort(400)
    for event in json.loads(body)["events"]:
        if event["type"] == "message" and event["message"]["type"] == "text":
            print(f"受信: {event['message']['text']}")
            reply_message(event["replyToken"], ask_groq(event["message"]["text"]))
    return "OK", 200

@app.route("/health", methods=["GET"])
def health():
    return "OK", 200

@app.route("/", methods=["GET"])
def index():
    return "Claude News LINE Bot 稼働中 ✅", 200

# gunicorn経由でもニュース監視スレッドを起動する
_news_thread_started = False
if not _news_thread_started:
    threading.Thread(target=news_loop, daemon=True).start()
    _news_thread_started = True

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=10000)
