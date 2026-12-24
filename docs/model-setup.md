# Choose a model

The assistant works with any server that offers the OpenAI-compatible chat API and JSON-schema output. Three settings in the ignored `.env` file select it:

```sh
FINOPS_LLM_BASE_URL=http://127.0.0.1:8080/v1
FINOPS_LLM_MODEL=qwen3-8b
FINOPS_LLM_API_KEY=
```

## On your machine

This is the setup used for the recorded results. It costs nothing per question, and no data leaves the computer.

1. Download a [llama.cpp release](https://github.com/ggml-org/llama.cpp/releases) for your system. The Vulkan build supports most GPUs.
2. Download [`Qwen3-8B-Q4_K_M.gguf`](https://huggingface.co/Qwen/Qwen3-8B-GGUF) (5 GB, Apache 2.0).
3. Start the server:

```sh
llama-server -m Qwen3-8B-Q4_K_M.gguf --alias qwen3-8b --host 127.0.0.1 --port 8080 -ngl 99 -c 8192 --jinja --reasoning-budget 0
```

It fits in 8 GB of video memory. `--reasoning-budget 0` turns off the model's long thinking mode.

## Hosted

Set the provider's OpenAI-compatible address, a model name and your key. Requests then have a cost and send the question and the evidence to that provider. That is acceptable here only because the data is fictional. No hosted model has been tested yet.

An API key is refused if the address is not `https` and not on this machine.

## No model

Everything except `python -m ask` works without one: the ledger, reconciliation, policy search, MCP tools and approvals. The test suite uses scripted models.
