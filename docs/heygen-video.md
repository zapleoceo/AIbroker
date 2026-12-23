# HeyGen Video through AI Broker

The default video provider remains Google Gemini. HeyGen is an explicit
option, not an automatic fallback or a feature open to everyone. This page supplements the default Gemini
video chapter in the API reference.

Submit to the existing asynchronous `POST /v1/video/jobs` route with
`provider: "heygen"` and optionally `model: "heygen/heygen-video-1"`.
Send the same `Idempotency-Key` only when retrying the same payload. Accepted
jobs return the standard polling URL. Completed jobs return MP4 including any
audio produced by the provider.

Supported here: 5–15 seconds, 480p or 768p, and 9:16, 16:9 or 1:1. A reference
image uses reference-to-video; without it the job is text-to-video. State
dialogue, room tone and any background effects in the prompt.

## Opening on an exact still

By default an image is only a reference: the subject is kept, the first frame is not.
To join clips, or to open on a given still, send with `image_base64`:

- `image_role: "first_frame"`: the image is the literal first frame (HeyGen mode
  `image_to_video`). Default `"reference"`, unchanged.
- `end_on_image: true` (optional, only with `first_frame`): the same image is also sent as
  `end_image`. HeyGen uses it to guide the last frame, which is not a promise of an exact match.

In this mode the output follows the image proportions and `aspect_ratio` is ignored, so crop the
still first. The prompt is sent as written, without the `<Picture 1>` sentence. With Gemini,
without an image, or with `end_on_image` alone the request is a `422` and no job is created. Both
fields are part of the idempotency payload when they are set. The video MCP tool does not take them.

## Price reserved

| USD per output second | 480p | 768p |
|---|---|---|
| Text only, or `first_frame` (with or without `end_on_image`) | 0.02 | 0.035 |
| Reference image | 0.04 | 0.06 |

A 15 s `first_frame` clip at 768p reserves $0.525. Checked 2026-12-23 against
[HeyGen's price table](https://help.heygen.com/en/articles/17272995), which lists no surcharge for
an end image. For reference images it lists less (0.025 and 0.05), but another HeyGen page says
0.06, so the higher rate stays.

## Access and operation

HeyGen access is opt-in per Broker project and requires the existing video
permission plus its provider-specific grant. Configure a scoped video key
using the normal provider credential flow. Keep vendor credentials out of
client applications. The change does not fund or enable a vendor account.

The `HeyGenVideoTransport` submits and polls the vendor job and retrieves
its media. `estimate_heygen_cost` reserves the applicable resolution and
reference-mode rate before the paid request.

See [HeyGen Video docs](https://developers.heygen.com/docs/models/heygen-video)
and the [separate API credits guide](https://help.heygen.com/en/articles/10060327-heygen-api-pricing-credits-explained).

Failed or unexpected HeyGen answers (POST and GET of the vendor video) are kept on
the job as `result_meta.provider_responses` by `note_provider_response()`, with the
status and a redacted body cut to 1000 characters. The client-visible job error carries only
the method, path and HTTP status of the last provider response (for example `(last provider
response: POST /v3/models/videos HTTP 403)`); the body stays in `result_meta` for operators.
An accepted submission whose receipt could not be stored keeps its `video_id` on the job.
An `unknown` outcome keeps its
budget hold until reconciliation; a job without a provider receipt is closed with
`POST /admin/media/jobs/{job_id}/resolve-no-submission` only after the provider confirms
that no video exists. See the media receipts plan for the full contract
(`resolve_unknown_without_submission`, `MediaNoSubmissionRequest`).

HeyGen's error-code docs (https://developers.heygen.com/docs/error-codes, checked
2026-12-13) do not document any HTTP status of `POST /v3/models/videos` as unbilled.
So a refused create is treated as possibly billed, 4xx included: the budget hold stays and
the job ends with the unknown outcome. An error on a poll or download after an accepted
create also keeps the hold. Vivix (disabled) has no documented rule either; its ambiguous
submissions keep their hold unchanged.
