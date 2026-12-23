# Recognizing changes in a short video

Use `POST /v1/jobs?queue=video.recognize` with a single user message.
The project must have both `llm:vision` and `llm:agent`. The Broker
checks these permissions again on poll and on an idempotent replay,
including after the subscription worker has claimed the job. Revoking
either scope denies further reads. Poll the returned
`poll_url` and reuse the same Idempotency-Key only for the original input.

```json
{
  "messages": [{
    "role": "user",
    "content": [
      {"type": "text", "text": "Where did the square move? Include timestamps."},
      {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,<base64 bytes>"}}
    ]
  }]
}
```

Send only non-personal material. Supply one inline MP4, MOV or WebM of up to
20 MiB, 120 seconds and 3840 × 2160 pixels by area. Optional text can have
up to 8000 characters. Omit the model, tools, paid tier and output schema.

`video_messages()` decodes the clip locally in a temporary directory.
It counts decoded frames and selects up to five images. The first
four targets are the start and the first three quarters of the clip.
The final slot is reserved for the last decoded frame so a late change
is visible. Each label gives the actual presentation time relative to the
first frame. The long edge is 768 pixels. The job stores the sampled
images and timing information. The original video is discarded. The
prompt includes audio presence and sample rate. There is no transcript.
Brief events between samples may be missed.

## Activation and billing

The deployment leaves a new queue inactive until an operator saves its
first version. Verify a synthetic clip on the subscription first. Use the
queue editor with kind `request_type`, capability `vision`, policy
`no_personal`, deadline 90000 ms and these exact ordered steps.

| Provider | Model | Tier | Timeout |
| --- | --- | --- | --- |
| codex-sub | codex-sub/gpt-6.3-astra | subscription | 60000 ms |
| gemini | gemini/gemini-3.5-flash-lite | free | 30000 ms |

The service binds this queue to project 2. `video_problem()` checks
access and the paid-continuation guard. The worker checks the scopes
(`llm:agent`, `llm:vision`) again before it starts the run. The subscription model is
registered only for this route. General model access and other queues
are unchanged. The App Server must confirm the pin before receiving
the sampled frames. No shell, client tools or resumed threads are used.

`video_fallback()` admits only availability, quota and timeout failures.
The reserve receives the same samples and has no paid tail. Authorization
or policy denial, an unexpected model and unclassified errors stop the job.
Inspect the route version, steps, chosen provider and billing in the job
receipt. Thread configuration identifies the configured model only.
The served-model field stays empty without independent response evidence.

Use the normal queue rollback operation with the current active version
and target 0 to return the first version to inactive.
