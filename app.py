import os
from flask import Flask, request, abort
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    MessagingApiBlob,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    MessageEvent,
    TextMessageContent,
    ImageMessageContent,
)
from google import genai as google_genai
from google.genai import types as genai_types

app = Flask(__name__)

configuration = Configuration(access_token=os.environ['LINE_CHANNEL_ACCESS_TOKEN'])
handler = WebhookHandler(os.environ['LINE_CHANNEL_SECRET'])

# タイムアウトを25秒に設定（LINEのWebhook 30秒制限に対応）
google_client = google_genai.Client(
    api_key=os.environ['GEMINI_API_KEY'],
    http_options=genai_types.HttpOptions(timeout=25),  # 秒単位
)

# 2026年無料枠: 1,500回/日, 15 RPM, マルチモーダル対応
# 代替: 'gemini-2.5-flash'（新しいが TPM が少ない）
GEMINI_MODEL = 'gemini-2.0-flash'

# ユーザーごとの会話状態をメモリで管理
user_states = {}

ANALYSIS_PROMPT = """あなたは断捨離の専門家AIです。
送られてきた写真を見て、写っているアイテムそれぞれについて「捨てる」「メルカリに出す」「残す」を判断してください。

判断基準：
- 捨てる：古い・壊れている・重複している・1年以上使っていなそう → 積極的に捨てる方向で！
- メルカリへ：状態が良くて値段がつきそうなもの
- 残す：明らかに毎日使うもの・貴重品

以下の形式で、絵文字を使って明るいトーンで返してください：

🗑 捨てる
・アイテム名
・アイテム名

📦 メルカリへ
・アイテム名

✅ 残す
・アイテム名

最後に断捨離の背中を押す一言を添えてください。

捨てたくないものがあれば「○○は捨てたくない」と送ってください！"""


@app.route("/callback", methods=['POST'])
def callback():
    signature = request.headers['X-Line-Signature']
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return 'OK'


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_image(event):
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        blob_api = MessagingApiBlob(api_client)

        # LINEから画像を取得
        content = blob_api.get_message_content(event.message.id)
        image_bytes = bytes(content) if not isinstance(content, bytes) else content
        user_id = getattr(event.source, 'user_id', 'unknown')

        try:
            # Gemini Flash で分析
            response = google_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[
                    ANALYSIS_PROMPT,
                    genai_types.Part.from_bytes(data=image_bytes, mime_type='image/jpeg')
                ]
            )
            result = response.text
            user_states[user_id] = {'phase': 'analyzed'}
        except Exception as e:
            result = f"⚠️ 分析中にエラーが発生しました。もう一度写真を送ってみてください！\n（エラー: {str(e)[:100]}）"
            user_states[user_id] = {}

        line_bot_api.reply_message(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=result)]
            )
        )


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text(event):
    user_id = getattr(event.source, 'user_id', 'unknown')
    text = event.message.text
    state = user_states.get(user_id, {})

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)

        if state.get('phase') == 'asking_last_used':
            # 「いつ使った？」への返答を受け取った
            item = state.get('item', 'そのアイテム')
            prompt = f"""ユーザーが「{item}」を最後に使ったのは「{text}」とのことです。
これを踏まえて、捨てる／残すの最終判断を短く明るく伝えてください。
- 1年以上前 → 「捨てましょう！使っていないなら手放す勇気を💪」
- 6ヶ月〜1年前 → 「捨てどきかもしれません...もう一度考えてみて！」
- 最近（6ヶ月以内） → 「それは残してOKです！ちゃんと使ってますね✅」
背中を押すトーンで、2〜3文で。"""
            try:
                response = google_client.models.generate_content(
                    model=GEMINI_MODEL,
                    contents=prompt
                )
                reply = response.text
            except Exception as e:
                reply = "⚠️ エラーが発生しました。もう一度試してください！"
            user_states[user_id] = {}

        elif any(kw in text for kw in ['捨てたくない', '残したい', 'やっぱりいる', 'これはいる', '待って', 'えっ']):
            reply = "そうですか！✋\nそのアイテムを最後に使ったのはいつですか？\n（例：「去年の夏」「先週」など）"
            user_states[user_id] = {'phase': 'asking_last_used', 'item': text}

        else:
            reply = "📸 部屋や棚の写真を送ってください！\n断捨離のお手伝いをします✨\n\n捨てたくないものがあれば「○○は捨てたくない」と送ってね！"
            user_states[user_id] = {}

        line_bot_api.reply_message(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=reply)]
            )
        )


if __name__ == "__main__":
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port)
