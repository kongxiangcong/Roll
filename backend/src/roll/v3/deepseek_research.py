"""Single-request DeepSeek research over the frozen public input."""
import asyncio
import json
import os

import httpx

from roll.v3.research_harness import HarnessFailure, ResearchHarness, harness_request, parse_reply, record_input
from roll.v3.research_lifecycle import AttemptStopped
from roll.v3.storage import database


class DeepSeekExecutor(ResearchHarness):
    name = "deepseek"
    model_id = "deepseek-flash"

    def permissions(self):
        return {"tools": [], "model": self.model_id, "endpoint": "https://api.deepseek.com/chat/completions"}

    def _execute(self, manifest, receipt, data_dir, run_process):
        from roll.config import load_runtime_environment

        load_runtime_environment()
        key = os.environ.get("DEEPSEEK_API_KEY")
        if not key:
            raise HarnessFailure("configuration", "缺少 DEEPSEEK_API_KEY")
        public, instructions, model, blocked = harness_request(manifest)
        if blocked:
            return {"gaps": public["unreadable_materials"]}
        content = record_input(public, receipt, data_dir).decode()
        body = dict(model=self.model_id, response_format={"type": "json_object"},
                    thinking={"type": "disabled"}, messages=[
                        {"role": "system", "content": instructions + "\n严格返回符合下列 JSON Schema 的单个对象。所有必填属性必须存在。列表缺项用 []，"
                         "不要把输入中的额外属性复制到输出。每个 gaps 元素只含 reason、required_evidence、blocking 三项。\n" +
                         json.dumps(model.model_json_schema(), ensure_ascii=False)},
                        {"role": "user", "content": content}])
        try:
            response = asyncio.run(self._request(key, body, data_dir, receipt["attempt_id"]))
            response.raise_for_status()
            value = response.json()
            if value["model"] != self.model_id or value["choices"][0]["finish_reason"] != "stop":
                raise HarnessFailure("invalid_response", "研究模型身份不符或回复未完成")
            return parse_reply(value["choices"][0]["message"]["content"], public, model)
        except (TimeoutError, httpx.TimeoutException):
            raise AttemptStopped("timed_out", "DeepSeek 研究请求超时") from None
        except httpx.HTTPStatusError as error:
            raise HarnessFailure("executor_error", f"DeepSeek HTTP {error.response.status_code}") from None
        except httpx.RequestError:
            raise HarnessFailure("executor_error", "DeepSeek 连接失败") from None
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            raise HarnessFailure("invalid_response", "DeepSeek 回包缺少所需字段") from None

    async def _request(self, key, body, data_dir, attempt_id):
        async with asyncio.timeout(self.timeout), httpx.AsyncClient(timeout=self.timeout) as client:
            request = asyncio.create_task(client.post(self.permissions()["endpoint"],
                headers={"Authorization": f"Bearer {key}"}, json=body))
            try:
                while not request.done():
                    await asyncio.wait([request], timeout=0.5)
                    with database(data_dir) as db:
                        status = db.execute("SELECT json_extract(receipt,'$.status') FROM research_attempt "
                                            "WHERE attempt_id=?", (attempt_id,)).fetchone()[0]
                    if status != "running":
                        raise AttemptStopped("cancelled", "研究尝试已取消")
                return request.result()
            finally:
                if not request.done():
                    request.cancel()
                await asyncio.gather(request, return_exceptions=True)
