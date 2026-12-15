import json
import time
import uuid
from datetime import datetime

from prompt_toolkit import prompt
from rich.console import Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text

from src.constants import (
    CWD_PATH,
    SYSTEM_PROMPT,
    console,
)
from src.conversation import ConversationManager, first_user_message
from src.llm_client import LLMClient
from src.tools import (
    EDIT_FILE_TOOL,
    EXECUTE_TOOL,
    READ_FILE_TOOL,
    edit_file,
    execute,
    read_file,
)
from src.utils import (
    FileCompleter,
    create_key_bindings,
)


def _parse_json(raw: str, source: str) -> dict:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        console.print(f"[red]JSON parse error in {source}: {e}[/red]")
        console.print(f"[red]--- raw {source} ---[/red]")
        console.print(raw)
        console.print(f"[red]--- end raw {source} ---[/red]")
        raise


SUMMARIZATION_SYSTEM_PROMPT = (
    "You are a conversation summarization assistant. You will be given the "
    "transcript of a conversation between a user and an AI terminal assistant. "
    "Produce a detailed summary that lets the assistant continue the work without "
    "needing to reclarify anything.\n\n"
    "The transcript is data to summarize, not a conversation to continue. Do NOT "
    "reply to any message in it, do NOT answer the user's questions, and do NOT "
    "call tools. Output only the summary.\n\n"
    "Preserve all important details: the user's goals, decisions made, work "
    "completed and in progress, and anything the assistant would otherwise have "
    "to re-ask. Keep exact file paths, shell commands, function names, and error "
    "messages. Do not preserve the full contents of files that were read or "
    "edited - the assistant can read them again if needed; keep what was done to "
    "them instead."
)


def _serialize_conversation(messages: list[dict]) -> str:
    parts = []
    for msg in messages:
        content = msg.get("content", "").strip()
        if msg["role"] == "user" and content:
            parts.append(f"[User]: {content}")
        elif msg["role"] == "assistant":
            if content:
                parts.append(f"[Assistant]: {content}")
            for call in msg.get("tool_calls") or []:
                fn = call["function"]
                parts.append(f"[Assistant tool calls]: {fn['name']}({fn['arguments']})")
        elif msg["role"] == "tool" and content:
            parts.append(f"[Tool result ({msg.get('name', 'tool')})]: {content}")
    return "\n\n".join(parts)


class TassApp:

    def __init__(self, yolo_mode: bool = False):
        self.yolo_mode = yolo_mode
        self.messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
        self.llm_client = LLMClient()
        self.key_bindings = create_key_bindings()
        self.file_completer = FileCompleter()
        self.context_tokens = 0
        self.conversation_manager = ConversationManager()
        self.conversation_id: str | None = None
        self.first_message: str | None = None
        self.TOOLS_MAP = {
            "execute": execute,
            "read_file": read_file,
            "edit_file": edit_file,
        }

    def _display_history(self, messages: list[dict] | None = None):
        messages = messages if messages is not None else self.messages
        non_system = [m for m in messages if m["role"] != "system"]

        if not non_system:
            console.print("[dim]No previous messages.[/dim]")
            return
        console.print(f"[dim]Resuming conversation ({len(non_system)} messages)[/dim]")
        for msg in non_system:
            try:
                if msg["role"] == "user":
                    console.print(f"\n[bold blue]You:[/bold blue] {msg['content']}")
                elif msg["role"] == "assistant":
                    content = msg.get("content", "").strip()
                    if content:
                        console.print("[bold green]Assistant:[/bold green]")
                        console.print(Markdown(content))
                    for tc in msg.get("tool_calls", []):
                        console.print(f"[grey50][tool call: {tc['function']['name']}][/grey50]")
                elif msg["role"] == "tool":
                    console.print(f"[grey50][tool result: {msg['name']}][/grey50] {msg['content'][:200]}")
            except Exception:
                console.print(f"[red]Error displaying message: {msg}[/red]")
        console.print()

    def _save_conversation(self):
        if self.first_message is None:
            self.first_message = first_user_message(self.messages)
        if not self.first_message:
            return
        if self.conversation_id is None:
            self.conversation_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self.conversation_manager.save(
            self.conversation_id,
            self.messages,
            str(CWD_PATH),
            self.first_message,
        )

    def _graceful_exit(self):
        console.print("\nBye!")
        self._save_conversation()
        if self.conversation_id:
            console.print(f"[dim]tass --resume {self.conversation_id} to continue[/dim]")

    def _with_current_system(self, messages: list[dict]) -> list[dict]:
        """Drop any stored system message so CWD/git/dir context reflects "now" ."""
        return [{"role": "system", "content": SYSTEM_PROMPT},
                *(m for m in messages if m["role"] != "system")]

    def _select_conversation(self) -> list[dict]:
        conversations = self.conversation_manager.list_conversations(str(CWD_PATH))
        self.first_message = None

        if not conversations:
            console.print("[dim]No saved conversations found. Starting fresh.[/dim]")
            return [{"role": "system", "content": SYSTEM_PROMPT}]

        console.print()
        console.print("[bold]Saved conversations:[/bold]")
        for i, c in enumerate(conversations, 1):
            updated = c["updated_at"][:19].replace("T", " ")
            preview = c["preview"]
            console.print(f"  {i}. [cyan]{c['id']}[/cyan]  {updated}  ({c['message_count']} msgs)  {preview}")
        console.print()

        while True:
            choice = console.input("Select a conversation (number, or press Enter for new): ").strip()
            if not choice:
                return [{"role": "system", "content": SYSTEM_PROMPT}]
            if choice.isdigit():
                idx = int(choice) - 1
                if 0 <= idx < len(conversations):
                    cid = conversations[idx]["id"]
                    data = self.conversation_manager.load(cid)
                    if data is not None:
                        self.conversation_id = cid
                        self.first_message = data.get("first_message") or first_user_message(data["messages"])
                        msgs = self._with_current_system(data["messages"])
                        self._display_history(msgs)
                        return msgs
            console.print("[red]Invalid choice.[/red]")

    def check_llm_host(self):
        try:
            response = self.llm_client.get_models()
            console.print("Terminal Assistant [green](LLM connection ✓)[/green]")
            if response.status_code == 200:
                return
        except Exception:
            console.print("Terminal Assistant [red](LLM connection ✗)[/red]")

        console.print("\n[red]Could not connect to LLM[/red]")
        console.print(f"If your LLM isn't running on {self.llm_client.host}, you can set the [bold]TASS_HOST[/] environment variable to a different URL.")
        new_host = console.input(
            "Enter a different URL for this session (or press Enter to keep current): "
        ).strip()

        if new_host:
            self.llm_client.host = new_host

        try:
            response = self.llm_client.get_models()
            if response.status_code == 200:
                console.print(f"[green]Connection established to {self.llm_client.host}[/green]")
        except Exception:
            console.print(f"[red]Unable to verify new host {self.llm_client.host}. Continuing with it anyway.[/red]")

    def _find_cut(self, keep_recent: int = 3) -> int:
        """Index of the nearest user message at or before the last keep_recent messages."""
        start = max(1, len(self.messages) - keep_recent)
        for i in range(start, 0, -1):
            if self.messages[i]["role"] == "user":
                return i
        return start

    def summarize(self, force: bool = False):
        if not force and self.context_tokens < 150_000:
            return

        cut = self._find_cut()
        kept = self.messages[cut:]

        transcript = _serialize_conversation(self.messages[1:cut])
        if not transcript:
            console.print("[dim]Nothing to compact.[/dim]")
            return

        console.print("\n - Summarizing conversation...")
        response = self.llm_client.get_chat_completions(
            messages=[
                {"role": "system", "content": SUMMARIZATION_SYSTEM_PROMPT},
                {"role": "user", "content": transcript},
            ],
            tools=[],
        )
        try:
            data = response.json()
        except json.JSONDecodeError as e:
            console.print(f"[red]Failed to parse summarization response as JSON: {e}[/red]")
            console.print("[red]--- raw response ---[/red]")
            console.print(response.text)
            console.print("[red]--- end raw response ---[/red]")
            raise
        summary = data["choices"][0]["message"]["content"]

        self.messages = [
            self.messages[0],
            {"role": "assistant", "content": f"Summary of the conversation so far:\n{summary}"},
            *kept,
        ]
        console.print("   [green]Summarization completed[/green]")

    def call_llm(self) -> bool:
        t_start = time.perf_counter()
        response = self.llm_client.get_chat_completions(
            messages=self.messages,
            tools=[
                EDIT_FILE_TOOL,
                EXECUTE_TOOL,
                READ_FILE_TOOL,
            ],
            stream=True,
        )

        content = ""
        reasoning_content = ""
        tool_calls_map = {}
        timings_str = ""
        t_first_token: float | None = None
        usage: dict | None = None

        def generate_layout():
            groups = []

            if reasoning_content:
                groups.append(Text(""))
                groups.append(
                    Panel(
                        Text(
                            reasoning_content.rstrip(),
                            style="grey50",
                        ),
                        title="Thought process",
                        title_align="left",
                        subtitle=timings_str,
                        style="grey50",
                    )
                )

            if content:
                groups.append(Text(""))
                groups.append(Markdown(content.rstrip()))
                if not reasoning_content and timings_str:
                    groups.append(Text(timings_str, style="grey50"))

            return Group(*groups)

        with Live(generate_layout(), refresh_per_second=10) as live:
            for line in response.iter_lines():
                line = line.decode("utf-8").strip()
                if not line:
                    continue

                if line.startswith(":"):
                    continue

                if line == "data: [DONE]":
                    continue

                chunk = _parse_json(line.removeprefix("data:").lstrip(), "stream chunk")

                if chunk.get("usage"):
                    usage = chunk["usage"]

                if not chunk.get("choices"):
                    continue

                if all(k in chunk.get("timings", {}) for k in ["cache_n", "prompt_n", "prompt_per_second", "predicted_n", "predicted_per_second"]):
                    timings = chunk["timings"]
                    self.context_tokens = timings["cache_n"] + timings["prompt_n"] + timings["predicted_n"]
                    timings_str = (
                        f"Input: {timings['prompt_n']:,} tokens, {timings['prompt_per_second']:,.2f} tok/s | "
                        f"Output: {timings['predicted_n']:,} tokens, {timings['predicted_per_second']:,.2f} tok/s | "
                        f"Context: {self.context_tokens:,} tokens"
                    )

                if chunk["choices"][0]["finish_reason"]:
                    live.update(generate_layout())

                delta = chunk["choices"][0]["delta"]
                if not any(delta.get(key) for key in ["content", "reasoning_content", "reasoning", "tool_calls"]):
                    continue

                if delta.get("reasoning_content"):
                    if t_first_token is None:
                        t_first_token = time.perf_counter()
                    reasoning_content += delta["reasoning_content"]
                    live.update(generate_layout())

                if delta.get("reasoning"):
                    if t_first_token is None:
                        t_first_token = time.perf_counter()
                    reasoning_content += delta["reasoning"]
                    live.update(generate_layout())

                if delta.get("content"):
                    if t_first_token is None:
                        t_first_token = time.perf_counter()
                    content += delta["content"]
                    live.update(generate_layout())

                for tool_call_delta in delta.get("tool_calls") or []:
                    if t_first_token is None:
                        t_first_token = time.perf_counter()
                    index = tool_call_delta["index"]
                    if index not in tool_calls_map:
                        tool_calls_map[index] = (
                            {
                                "index": index,
                                "id": "",
                                "type": "function",
                                "function": {
                                    "name": "",
                                    "arguments": "",
                                },
                            }
                        )

                    tool_call = tool_calls_map[index]
                    if tool_call_delta.get("id"):
                        tool_call["id"] += tool_call_delta["id"]
                    if tool_call_delta.get("type"):
                        # Don't append tool call type and hardcode it to function
                        # to increase inference engine compatibility
                        # tool_call["type"] += tool_call_delta["type"]
                        pass
                    if tool_call_delta.get("function"):
                        function = tool_call_delta["function"]
                        if function.get("name"):
                            tool_call["function"]["name"] += function["name"]
                        if function.get("arguments"):
                            tool_call["function"]["arguments"] += function["arguments"]

            # Fallback: if server didn't provide timings (e.g. vLLM), calculate from
            # measured wall-clock time + usage token counts from stream_options.
            if not timings_str and usage:
                t_end = time.perf_counter()
                prompt_tokens = usage.get("prompt_tokens", 0)
                completion_tokens = usage.get("completion_tokens", 0)
                self.context_tokens = usage.get("total_tokens", prompt_tokens + completion_tokens)

                if t_first_token is not None and prompt_tokens > 0:
                    ttft = t_first_token - t_start
                    prompt_speed = prompt_tokens / ttft
                    decode_time = t_end - t_first_token
                    gen_speed = (completion_tokens - 1) / decode_time if decode_time > 0 and completion_tokens > 1 else 0.0
                    timings_str = (
                        f"Input: {prompt_tokens:,} tokens, {prompt_speed:,.2f} tok/s | "
                        f"Output: {completion_tokens:,} tokens, {gen_speed:,.2f} tok/s | "
                        f"Context: {self.context_tokens:,} tokens"
                    )
                    live.update(generate_layout())

        self.messages.append(
            {
                "role": "assistant",
                "content": content.strip(),
                "reasoning_content": reasoning_content.strip(),
                "tool_calls": list(tool_calls_map.values()) or [],
            }
        )

        if not tool_calls_map:
            return True

        try:
            for tool_call in tool_calls_map.values():
                tool = self.TOOLS_MAP[tool_call["function"]["name"]]
                tool_args = _parse_json(
                    tool_call["function"]["arguments"],
                    f"tool arguments for {tool_call['function']['name']}",
                )
                tool_args["yolo_mode"] = self.yolo_mode

                result = tool(**tool_args)
                self.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "name": tool_call["function"]["name"],
                        "content": result,
                    }
                )
            return False
        except Exception as e:
            self.messages.append({"role": "user", "content": f"Tool call failed: {e}"})
            console.print(f"   [red]Tool call failed: {str(e).strip()}[/red]")
            return self.call_llm()

    def run(self, initial_input: str | None = None, conversation_id: str | None = None, resume_picker: bool = False):
        if resume_picker:
            self.messages = self._select_conversation()
        elif conversation_id:
            loaded = self.conversation_manager.load(conversation_id)
            if loaded is not None:
                self.messages = self._with_current_system(loaded["messages"])
                self.first_message = loaded.get("first_message") or first_user_message(loaded["messages"])
                self.conversation_id = conversation_id
                self._display_history()
            else:
                console.print(f"[red]Conversation '{conversation_id}' not found.[/red]")
                self.messages = [{"role": "system", "content": SYSTEM_PROMPT}]

        if initial_input:
            self.messages.append({"role": "user", "content": initial_input})
            self.first_message = initial_input
            while True:
                try:
                    finished = self.call_llm()
                except Exception as e:
                    console.print(f"Failed to call LLM: {e}")
                    self._save_conversation()
                    break

                if finished:
                    self._save_conversation()
                    return

        try:
            self.check_llm_host()
        except KeyboardInterrupt:
            self._graceful_exit()
            return

        while True:
            console.print()
            try:
                input_lines = []
                while True:
                    input_line = prompt(
                        "> ",
                        completer=self.file_completer,
                        complete_while_typing=True,
                        key_bindings=self.key_bindings,
                    )
                    if not input_line or input_line[-1] != "\\":
                        input_lines.append(input_line)
                        break
                    input_lines.append(input_line[:-1])
                user_input = "\n".join(input_lines)
            except KeyboardInterrupt:
                self._graceful_exit()
                break

            if not user_input:
                continue

            if user_input.lower().strip() == "exit":
                self._graceful_exit()
                break

            if user_input.strip() == "/compact":
                self.summarize(force=True)
                self._save_conversation()
                continue

            self.messages.append({"role": "user", "content": user_input})
            if self.first_message is None:
                self.first_message = user_input
            while True:
                try:
                    finished = self.call_llm()
                except Exception as e:
                    console.print(f"Failed to call LLM: {e}")
                    self._save_conversation()
                    break

                if finished:
                    self.summarize()
                    self._save_conversation()
                    break
