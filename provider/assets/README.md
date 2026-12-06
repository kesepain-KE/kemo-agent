# Framework tokenizer

All providers and models use the same pinned DeepSeek V4 tokenizer for local
text counting. Provider-reported usage remains authoritative for actual requests;
local counts are used for capacity checks and missing or estimated usage fields.

- Source: [DeepSeek Recipe V4 tokenizer](https://github.com/deepseek-ai/deepseek-recipe/blob/935817c66f5d6e64838f419692545f06787e485f/static/tokenizers/v4/tokenizer.json)
- Upstream JSON SHA-256:
  `97d2f31b020d18b5aee5c9b3d5b4efb10ea210f3fe3f7dffe3f1cd90542d6b19`
- License: [MIT](https://github.com/deepseek-ai/deepseek-recipe/blob/935817c66f5d6e64838f419692545f06787e485f/static/tokenizers/LICENSE).
  The original license and copyright notice are included as
  `deepseek_v4_tokenizer/LICENSE`.
- Archive SHA-256:
  `8f00112b1fe10cde2b5b04e117894853fc854134160b7196087a90e212257441`
- `deepseek_v4_tokenizer/tokenizer.json` SHA-256:
  `89085f12ef79460ac5f66d1119325ddfc694b4ab209d80bbd81d35f081dc9614`

The only changes to the upstream JSON are in `added_tokens`. Set `content` for
IDs 129264–129270 to `<image>`, `</table>`, `<table>`, `</td>`, `<td>`, `</tr>`
and `<tr>`, in that order, and ID 129279 to `<｜image｜>`. Set `special` to
`true` for these entries. Leave all other bytes as they are, including whitespace.
The result matches the previously loaded JSON byte for byte, so the tokenizer
ID and existing CardStream counts stay valid.

The archive contains only the derived JSON and the upstream MIT license.
`provider/tokenizer.py` verifies the archive and loads the JSON using
`tokenizers`, without network downloads or a Transformers/PyTorch model.

The asset has no truncation or padding configured. `add_special_tokens=False`
counts text without automatically adding BOS/EOS. Request framing and native
media reserves are framework estimates, not a provider billing guarantee.

The release collector includes this directory. New source assets must be included
in the release checkout; `deploy/pack.py --include-untracked` is available for
local development packaging.
