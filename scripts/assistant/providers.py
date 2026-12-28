"""The providers that the owner can choose by name, and the programs for a computer at home.

Every address, format and page was looked up in the provider's own documentation on the day in CHECKED, and docs/ASSISTANT.md has
the same list. `format` is a class in formats.py. `says` repeats what the provider's own page says about data; the page counts.
`list` is how its list of models tells which ones can use tools, if it tells that.
A provider without documentation for one of the three formats does not belong here: the owner can enter its address."""

CHECKED = "2026-12-28"

PROVIDERS = [
    {"id": "openai", "name": "OpenAI", "company": "OpenAI", "address": "https://api.openai.com/v1", "format": "responses",
     "key": "https://platform.openai.com/api-keys", "prices": "https://developers.openai.com/api/docs/pricing", "data": "https://developers.openai.com/api/docs/guides/your-data",
     "says": "OpenAI says it does not train its models with it unless you agree, and keeps it for up to 30 days to find abuse."},
    {"id": "anthropic", "name": "Claude", "company": "Anthropic", "address": "https://api.anthropic.com/v1", "format": "messages",
     "key": "https://platform.claude.com/docs/en/get-api-key", "prices": "https://platform.claude.com/docs/en/about-claude/pricing",
     "data": "https://privacy.claude.com/en/articles/7996868-is-my-data-used-for-model-training", "says": "Anthropic says it does not train its models with it unless you agree."},
    {"id": "google", "name": "Gemini", "company": "Google", "address": "https://generativelanguage.googleapis.com/v1beta/openai", "format": "chat", "usage": True,
     "key": "https://aistudio.google.com/apikey", "prices": "https://aistudio.google.com/docs/pricing", "data": "https://aistudio.google.com/docs/terms",
     "says": "With a free key, Google uses it to improve its products, people may read it, and Google itself says to send nothing personal. With a paid key it does not."},
    {"id": "mistral", "name": "Mistral", "company": "Mistral AI", "address": "https://api.mistral.ai/v1", "format": "chat", "list": "capabilities",
     "key": "https://docs.mistral.ai/getting-started/quickstarts/studio/activate-and-generate-api-key", "prices": "https://docs.mistral.ai/inference/pricing",
     "data": "https://help.mistral.ai/en/articles/347617-do-you-use-my-user-data-to-train-your-artificial-intelligence-models",
     "says": "Mistral says it may train its models with it, above all in the free mode. You can switch that off in your account there."},
    {"id": "groq", "name": "Groq", "company": "Groq", "address": "https://api.groq.com/openai/v1", "format": "chat",
     "key": "https://console.groq.com/keys", "prices": "https://console.groq.com/docs/models", "data": "https://console.groq.com/docs/your-data",
     "says": "Groq says it does not train its models with it, and may keep it for up to 30 days to find faults and abuse."},
    {"id": "openrouter", "name": "OpenRouter", "company": "OpenRouter", "address": "https://openrouter.ai/api/v1", "format": "chat", "list": "supported_parameters",
     "key": "https://openrouter.ai/keys", "prices": "https://openrouter.ai/pricing", "data": "https://openrouter.ai/docs/guides/privacy/data-collection",
     "says": "OpenRouter passes it on to another company that runs the model. It says it does not keep the text itself; the other company has its own rules."},
    {"id": "deepseek", "name": "DeepSeek", "company": "DeepSeek", "address": "https://api.deepseek.com", "format": "chat", "usage": True, "more": {"thinking": {"type": "disabled"}},
     "key": "https://platform.deepseek.com/", "prices": "https://api-docs.deepseek.com/quick_start/pricing/", "data": "https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html",
     "says": "DeepSeek says it stores data in the People's Republic of China and may train its models with it. You can object by e-mail."},
    {"id": "grok", "name": "Grok", "company": "SpaceXSI (xAI)", "address": "https://api.grok.com/v1", "format": "responses",
     "key": "https://console.x.ai/team/default/api-keys", "prices": "https://docs.grok.com/docs/models", "data": "https://docs.grok.com/developers/faq/security",
     "says": "Its makers say they do not train models with it unless you agree, and delete it after 30 days."},
]
BY_ID = {p["id"]: p for p in PROVIDERS}
OTHER = "other"                 # an address of the owner's own, in the format "chat"

# Port and path of the program's own documentation. llama-server has had different ports, so our command names one.
PROGRAMS = [
    {"id": "ollama", "name": "Ollama", "port": 11434, "path": "/v1", "steps": [
        "Set two environment variables for Ollama: OLLAMA_HOST=0.0.0.0:11434, so that it listens for other computers, and OLLAMA_CONTEXT_LENGTH=8192, because its usual 4096 is too small.",
        "Start Ollama again, and get a model that can use tools."],
     "where": "https://docs.ollama.com/faq"},
    {"id": "lmstudio", "name": "LM Studio", "port": 1234, "path": "/v1", "steps": [
        "Load a model that can use tools, with a context length of 8192 or more.", "Start the server and switch on “Serve on Local Network”."],
     "where": "https://lmstudio.ai/docs/developer/core/server/serve-on-network"},
    {"id": "llamacpp", "name": "llama.cpp", "port": 8080, "path": "/v1", "steps": ["Start it with: llama-server -m MODEL.gguf --host 0.0.0.0 --port 8080 -c 8192 --jinja"],
     "where": "https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md"},
]

# The model that was measured, see docs/ASSISTANT.md. Size and checksum: huggingface.co, compared with the file that was measured.
PHONE_MODEL = {"name": "Qwen3.5-4B, Q4_0", "file": "Qwen3.5-4B-Q4_0.gguf", "bytes": 2583221408, "licence": "Apache 2.0",
               "sha256": "298fcb5fe7a77ccc79745ae24751560c5ac56874caff4bb39b1f2055bd72b8bb",
               "address": "https://huggingface.co/unsloth/Qwen3.5-4B-GGUF/resolve/main/Qwen3.5-4B-Q4_0.gguf", "page": "https://huggingface.co/unsloth/Qwen3.5-4B-GGUF"}
