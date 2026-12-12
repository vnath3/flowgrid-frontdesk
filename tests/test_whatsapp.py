import json

import httpx
import pytest

from frontdesk.whatsapp import WhatsAppClient


def make_client(handler, token="tok", pnid="123"):
    return WhatsAppClient(token=token, phone_number_id=pnid,
                          graph_version="v26.0", transport=httpx.MockTransport(handler))


def ok_handler(captured):
    def handler(request: httpx.Request):
        captured.append(request)
        return httpx.Response(200, json={"messages": [{"id": "wamid.ABC"}]})
    return handler


def test_send_text_shape_and_auth():
    seen = []
    res = make_client(ok_handler(seen)).send_text("919800000000", "Hello", reply_to="wamid.IN")
    assert res.ok and res.message_id == "wamid.ABC"
    req = seen[0]
    assert str(req.url) == "https://graph.facebook.com/v26.0/123/messages"
    assert req.headers["Authorization"] == "Bearer tok"
    body = json.loads(req.content)
    assert body["type"] == "text"
    assert body["to"] == "919800000000"
    assert body["text"]["body"] == "Hello"
    assert body["context"] == {"message_id": "wamid.IN"}


def test_send_buttons_shape():
    seen = []
    res = make_client(ok_handler(seen)).send_buttons(
        "919800000000", "Approve reply?", [("ok:1", "Send"), ("edit:1", "Edit")])
    assert res.ok
    body = json.loads(seen[0].content)
    btns = body["interactive"]["action"]["buttons"]
    assert [b["reply"]["id"] for b in btns] == ["ok:1", "edit:1"]
    assert body["interactive"]["type"] == "button"


@pytest.mark.parametrize("buttons, err", [
    ([], "1-3 buttons"),
    ([("a", "1"), ("b", "2"), ("c", "3"), ("d", "4")], "1-3 buttons"),
    ([("a", "x" * 21)], "1-20"),
    ([("", "Send")], "button id"),
])
def test_button_validation_never_calls_api(buttons, err):
    seen = []
    res = make_client(ok_handler(seen)).send_buttons("91980", "body", buttons)
    assert not res.ok and err in res.error
    assert seen == []


def test_template_with_params():
    seen = []
    res = make_client(ok_handler(seen)).send_template("91980", "lead_followup", "mr", ["Rahul"])
    assert res.ok
    body = json.loads(seen[0].content)
    assert body["template"]["language"]["code"] == "mr"
    assert body["template"]["components"][0]["parameters"][0]["text"] == "Rahul"


def test_api_error_is_returned_not_raised():
    def handler(request):
        return httpx.Response(400, json={"error": {"code": 131047, "message": "Re-engagement message"}})
    res = make_client(handler).send_text("91980", "hi")
    assert not res.ok and res.status_code == 400
    assert "131047" in res.error


def test_network_error_is_returned_not_raised():
    def handler(request):
        raise httpx.ConnectTimeout("slow")
    res = make_client(handler).send_text("91980", "hi")
    assert not res.ok and "network error" in res.error


def test_not_configured():
    seen = []
    res = make_client(ok_handler(seen), token="").send_text("91980", "hi")
    assert not res.ok and "not configured" in res.error
    assert seen == []


def test_empty_and_too_long_text():
    seen = []
    c = make_client(ok_handler(seen))
    assert not c.send_text("91980", "   ").ok
    assert not c.send_text("91980", "x" * 4097).ok
    assert seen == []


def test_mark_read():
    seen = []
    assert make_client(ok_handler(seen)).mark_read("wamid.IN").ok
    assert json.loads(seen[0].content) == {"messaging_product": "whatsapp", "status": "read", "message_id": "wamid.IN"}
