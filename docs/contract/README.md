# Contract v1 (pinned copy)

How a MeshCoreNet station talks to its club's website: [`CONTRACT.md`](CONTRACT.md), with
the examples in [`fixtures/`](fixtures/) that both sides test against.

These files are a **byte-for-byte copy** of `docs/mesh/` in
[KD5DX/mcarc](https://github.com/KD5DX/mcarc) at commit `8628cf4`, where the first website
implementation lives. Until this repository becomes their canonical home, change them there
and copy them here again; never edit them here alone. To check the copy:

```sh
for f in CONTRACT.md fixtures/net-1.json fixtures/net-1.expected.json fixtures/signing.json; do
  git -C ../mcarc show 8628cf4:docs/mesh/$f | cmp - docs/contract/$f && echo "same: $f"
done
```

`CONTRACT.md` links to `../MESH_NET_DESIGN.md`, which is in the mcarc repository.

⚠️ `fixtures/signing.json` holds **test-only** key pairs whose private halves are public.
Never register them with a club's website.
