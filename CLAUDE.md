# Cave Noire Decompilation

## Wiki location

The project wiki is **not** a folder in this repo. It's the GitHub wiki
(`soulflyman/cave-noire-decomp.wiki`), checked out as a sibling directory next to this
project:

```
../cave-noire-decomp.wiki/
```

To read or edit wiki pages, go there directly - it's a normal git repo, just `cd`, edit,
`git add`/`commit`/`push` like any other repo. If it's missing (fresh machine), clone it:

```
git clone git@github.com:soulflyman/cave-noire-decomp.wiki.git ../cave-noire-decomp.wiki
```

`tools/sprite_atlas.py` writes directly into that sibling repo (see `WIKI_ROOT` in the
script) - it only writes files, it does not commit or push for you.

## Standing rules

- Only push to any remote (this repo or the wiki repo) when explicitly asked.
- Always verify a bit-identical rebuild (`cd src && make`, MD5
  `10d92861e262069ce31559e12b927aa0`) after any `.asm` source change, before committing.
