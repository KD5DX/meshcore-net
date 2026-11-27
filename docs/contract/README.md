# Contract v1

How a MeshCoreNet station talks to its club's website: [`CONTRACT.md`](CONTRACT.md), with
the examples in [`fixtures/`](fixtures/) that both sides test against.

**This is the canonical copy.** [KD5DX/mcarc](https://github.com/KD5DX/mcarc), the first
website implementation, keeps a pinned copy in `docs/mesh/` for its own tests. Change the
contract here first, then copy it there. To compare the two (from a checkout of each, side by
side):

```sh
for f in CONTRACT.md fixtures/net-1.json fixtures/net-1.expected.json fixtures/signing.json; do
  cmp docs/contract/$f ../mcarc/docs/mesh/$f && echo "same: $f"
done
```

Anything that changes the meaning of an existing field is schema 2 (see "Versioning").

⚠️ `fixtures/signing.json` holds **test-only** key pairs whose private halves are public.
Never register them with a club's website.
