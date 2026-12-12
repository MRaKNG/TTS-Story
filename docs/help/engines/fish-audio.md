# Fish Audio

Fish Audio provides multilingual synthesis and per-passage delivery cues. TTS-Story can send a saved Voice Prompt with its transcript for inline cloning, or synthesize with a Fish Audio Voice ID.

## Connect Fish Audio

![Engine tabs in Settings](../../../static/help/screenshots/engine-settings-navigation.png)

1. Open [Settings → Engines → Fish Audio](app:settings/fish-audio).
2. Select **Fish Audio API** and enter a Fish Audio Developers key, or select **OpenRouter** and enter an OpenRouter key. The direct service uses `https://api.fish.audio`. OpenRouter can reuse a key already configured for its official API.
3. Keep **Free Only** enabled and select **S3 Pro Free**. Click **Save provider**.
4. Click **Check connection** to validate the saved key. Click **Test voice** to generate and listen to a short clip using the saved model and default voice. Edit the sample text or add a delivery cue if needed.
5. In Generate, select **Fish Audio** for the job.

The API format controls how audio arrives through the direct API. OpenRouter uses MP3 and sends S3 Pro Free requests as `fish-audio/s3-pro:free`. TTS-Story converts the response to WAV internally for chunk review, merging and export. The provider speaking rate multiplies job or speaker speed within the supported 0.5–2.0 range. For a first test, use one parallel request. [OpenRouter S3 Pro Free](https://openrouter.ai/fish-audio/s3-pro:free)

## Cast the speakers

- **Voice Prompt:** Create and save a candidate with [Qwen3 VoiceDesign](help:engine-qwen3), or select an imported recording in [Voice Prompts](help:voice-prompts). Add the exact words spoken in the recording. In Speaker Properties, choose **Voice Prompt (inline clone)** and select the sample. You can play the sample or synthesize a fresh test line. TTS-Story sends WAV, MP3 or FLAC audio and its transcript directly with each synthesis request. Imported M4A and OGG samples are converted to WAV for the request. This uses the existing local library and requires no separate Fish Audio voice model.
- **Fish Audio Voice ID:** Copy the ID of a public or account voice and enter it in Speaker Properties. A blank field inherits the default Fish Voice ID in Settings, or uses the API default if that is also blank. [Fish Audio Voice Library](https://fish.audio/discovery/)

For long productions, use a clear single-speaker sample and check a few representative lines in the book's language before starting the whole job. TTS-Story accepts reference files up to 8 MiB. The sample and spoken text are sent to the configured endpoint.

## Direct a passage

Use the existing TTS-Story direction block immediately before a speaker's lines. Directed text preparation can add these blocks through the usual LLM workflow.

```text
[direction]шёпотом[/direction]
[narrator]Ночь опустилась.[/narrator]
[direction]удивление[/direction]
[hero]Ты вернулся![/hero]
```

With S3 Pro Free, these directions go to Fish Audio as `[whispering]` and `[surprised]`. You can also use `shouting`, `laughing`, `scared`, `angry`, `sad`, `sarcastic`, `calm narration` or a short audible delivery description. In Library, edit **Voice Direction** to regenerate one line. [Fish Audio emotion control](https://docs.fish.audio/developer-guide/core-features/emotions)

## Free usage and queue limits

Fish Audio documents `s3-pro-free` at $0 for testing, prototyping and development under fair-use limits. The TTS schema includes it for inline and multi-speaker voice references. TTS-Story sends each passage using its assigned voice and assembles the resulting chunks into the production. Availability of enough free capacity for a complete audiobook depends on the service and your account. [S3 Pro model card](https://docs.fish.audio/developer-guide/models-pricing/models/s3-pro) · [TTS API contract](https://docs.fish.audio/api-reference/endpoint/openapi-v1/text-to-speech) · [Pricing and rate limits](https://docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits)

Free Only blocks paid and unrecognized model IDs. With Free Only disabled, a paid or manually entered model requires confirmation for the selected provider and model. The direct Fish Audio API can serve unrecognized IDs as paid S3 Pro. Verify the ID before enabling it.

Fish Audio jobs pause on 402 or after exhausted 429 retries. Check the message in Queue, wait for the service or account limit to clear, and click **Resume**. Generated chunks are kept, including any parallel chunks already received when the limit arrived. Other transient errors use bounded backoff. On 400, 403 or 413, check the selected model, voice access, transcript and recording length. On 401, check the saved API key.
