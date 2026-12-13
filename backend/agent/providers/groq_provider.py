from time import perf_counter
from typing import Literal

from groq import APIError, APIStatusError, APITimeoutError, Groq, RateLimitError, omit
from groq.types.chat import ChatCompletion, ChatCompletionMessage
from groq.types.chat.chat_completion import Choice
from groq.types.chat.completion_create_params import ResponseFormat

from ..models import AgentContext, AgentDecision, TokenUsage
from ..prompts import system_prompt, user_message
from ..provider import DecisionError, ErrorKind
from ..validator import response_schema, validate_proposal


ResponseMode = Literal["strict", "json_object"]
STRICT_MODELS = frozenset({
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "meta-models/muse-spark-open",
})
GPT_OSS_MODELS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}


class GroqProvider:
    def __init__(
        self, client: Groq, *, model: str, max_output_tokens: int, response_mode: ResponseMode
    ):
        self._client = client
        self._model = model
        self._max_output_tokens = max_output_tokens
        if response_mode == "strict":
            self._format: ResponseFormat = {
                "type": "json_schema",
                "json_schema": {"name": "agentquest_decision_v1", "strict": True, "schema": response_schema()},
            }
        else:
            self._format = {"type": "json_object"}

    def generate_decision(self, context: AgentContext) -> AgentDecision:
        content = user_message(context)
        started = perf_counter()
        try:
            response = self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": system_prompt(context)},
                    {"role": "user", "content": content},
                ],
                n=1,
                max_completion_tokens=self._max_output_tokens,
                response_format=self._format,
                reasoning_effort="low" if self._model in GPT_OSS_MODELS else omit,
            )
        except APITimeoutError:
            raise DecisionError(ErrorKind.TIMEOUT, "Groq inference timed out.") from None
        except RateLimitError:
            raise DecisionError(ErrorKind.RATE_LIMIT, "Groq rate limit reached.") from None
        except APIStatusError as exc:
            body = exc.body
            if isinstance(body, dict):
                body = body.get("error", body)
            if isinstance(body, dict) and body.get("code") == "json_validate_failed":
                raise DecisionError(ErrorKind.SCHEMA_VALIDATION, "Groq rejected the generated JSON.") from None
            if exc.status_code in {400, 401, 403, 404, 422}:
                raise DecisionError(
                    ErrorKind.CONFIGURATION, "Groq rejected the credentials, model, or response settings."
                ) from None
            raise DecisionError(ErrorKind.SERVICE, "Groq inference failed.") from None
        except APIError:
            raise DecisionError(ErrorKind.SERVICE, "Groq inference failed.") from None
        latency_ms = (perf_counter() - started) * 1000

        if (not isinstance(response, ChatCompletion)
                or not isinstance(response.choices, list)
                or not isinstance(response.model, str)):
            raise DecisionError(ErrorKind.SERVICE, "Groq returned an invalid completion response.")
        if not response.choices:
            raise DecisionError(ErrorKind.EMPTY_RESPONSE, "Groq returned no completion.")
        if len(response.choices) != 1:
            raise DecisionError(ErrorKind.SCHEMA_VALIDATION, "Groq returned more than one completion.")
        choice = response.choices[0]
        if not isinstance(choice, Choice) or not isinstance(choice.message, ChatCompletionMessage):
            raise DecisionError(ErrorKind.SERVICE, "Groq returned an invalid completion choice.")
        if choice.finish_reason == "content_filter" or getattr(choice.message, "refusal", None):
            raise DecisionError(ErrorKind.EMPTY_RESPONSE, "Groq refused the proposal.")
        if choice.finish_reason != "stop" or choice.message.tool_calls:
            raise DecisionError(ErrorKind.SCHEMA_VALIDATION, "Groq did not finish a single JSON proposal.")

        proposal = validate_proposal(choice.message.content)
        usage = None
        if response.usage is not None:
            usage = TokenUsage(
                prompt_tokens=response.usage.prompt_tokens,
                completion_tokens=response.usage.completion_tokens,
                total_tokens=response.usage.total_tokens,
            )
        return AgentDecision(
            action=proposal.action,
            explanation=proposal.explanation,
            provider="groq",
            model=response.model,
            usage=usage,
            latency_ms=latency_ms,
        )
