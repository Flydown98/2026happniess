import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class Solapi:
    def __init__(self, key, secret, sender, channel, template):
        self.key = key
        self.secret = secret
        self.sender = sender
        self.channel = channel
        self.template = template

    def request(self, path, payload=None):
        date = datetime.now(timezone.utc).isoformat(timespec="seconds")
        salt = secrets.token_hex(16)
        signature = hmac.new(
            self.secret.encode(), (date + salt).encode(), hashlib.sha256
        ).hexdigest()
        authorization = f"HMAC-SHA256 apiKey={self.key}, date={date}, salt={salt}, signature={signature}"
        request = Request(
            "https://api.solapi.com/messages/v4/" + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": authorization, "Content-Type": "application/json"},
        )
        with urlopen(request, timeout=10) as response:
            return json.load(response)

    def send(self, application):
        return self.send_alimtalk(application["phone"], {
            "#{이름}": application["name"],
            "#{참가권번호}": application["ticket"],
            "#{참가토큰}": application["confirmation_token"],
        })

    def send_alimtalk(self, phone, variables):
        payload = {
            "showMessageList": True,
            "messages": [{
                "type": "ATA",
                "from": self.sender,
                "to": phone,
                "kakaoOptions": {
                    "pfId": self.channel,
                    "templateId": self.template,
                    "disableSms": True,
                    "variables": variables,
                },
            }],
        }
        try:
            response = self.request("send-many/fast", payload)
        except HTTPError as error:
            if error.code in (400, 401, 403, 404, 422):
                return "failed", None, f"HTTP {error.code}"
            raise
        failures = response.get("failedMessageList", [])
        if failures:
            return "failed", None, str(failures[0].get("statusCode", "접수 실패"))
        messages = response.get("messageList", [])
        if len(messages) == 1 and messages[0].get("messageId"):
            return "pending", messages[0]["messageId"], str(messages[0].get("statusCode", ""))
        group = response.get("groupInfo", {}).get("groupId")
        if group:
            return "pending", "group:" + group, ""
        return "unknown", None, ""

    def status(self, reference):
        if reference.startswith("group:"):
            query = {"groupId": reference.removeprefix("group:")}
        else:
            query = {"messageId": reference}
        messages = self.request("list?" + urlencode(query)).get("messageList", {})
        if len(messages) != 1:
            return None, ""
        message = next(iter(messages.values()))
        if message.get("type") != "ATA":
            return None, ""
        if "messageId" in query and message.get("messageId", next(iter(messages))) != reference:
            return None, ""
        if "groupId" in query and message.get("groupId") != query["groupId"]:
            return None, ""
        code = str(message.get("statusCode") or "")
        if code == "4000":
            return "confirmed", code
        if code == "3109" or message.get("dateReported") or (code.isdigit() and int(code) > 4000):
            return "failed", code
        return None, code
