from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import json
import sys


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body["messages"]
        tool_names = [item.get("name", "") for item in body.get("tools", [])]
        if not tool_names or not all(name.startswith("mcp__xiaobai__") for name in tool_names):
            print("unexpected tools", tool_names, flush=True)
            self.send_error(400)
            return
        if not "你是小白视频制作助手" in str(body.get("system", "")):
            self.send_error(400)
            return
        names = {name.rsplit("__", 1)[-1]: name for name in tool_names}
        prior = str(messages)
        latest = messages[-1]["content"]
        text = json.dumps(latest, ensure_ascii=False)
        is_tool = any(item["type"] == "tool_result" for item in latest)
        if "report-progress" in text and not is_tool:
            tool = ("report_progress", {"stage": "understanding"})
        elif "lookup" in text and not is_tool:
            tool = ("catalog_search", {"query": "Trouble Maker"})
        elif "prepare-plan" in text and not is_tool:
            tool = ("plan_init", {"blueprint": "trouble_maker", "topic": "测试"})
        elif "audit-upload" in text and not is_tool:
            tool = ("video_read", {"asset_id": text.split("audit-upload ")[1][:32]})
        else:
            tool = None
        if is_tool:
            response = "小白工具结果 " + ("成功" if "is_error" not in text or '"is_error": false' in text else "失败")
        else:
            response = "小白回复：有前文" if "conversation-anchor" in prior else "小白回复：收到"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def event(kind, **data):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data}, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()

        event("message_start", message={"id": "stub_message", "type": "message", "role": "assistant",
                                        "model": body["model"], "content": [], "stop_reason": None,
                                        "usage": {"input_tokens": 10, "output_tokens": 0}})
        if tool:
            event("content_block_start", index=0,
                  content_block={"type": "tool_use", "id": "tool_stub", "name": names[tool[0]], "input": {}})
            event("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": json.dumps(tool[1])})
        else:
            event("content_block_start", index=0, content_block={"type": "text", "text": ""})
            event("content_block_delta", index=0, delta={"type": "text_delta", "text": response})
        event("content_block_stop", index=0)
        event("message_delta", delta={"stop_reason": "tool_use" if tool else "end_turn"}, usage={"output_tokens": 7})
        event("message_stop")


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Model).serve_forever()
