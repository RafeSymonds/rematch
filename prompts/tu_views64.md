tu_views64_version: 1

You are making decompiled C 64-bit clean. {{ target_intro }} The C in {{ file }} already
compiles to exactly the original game. It will also be compiled for 64-bit hosts. TASK.md lists
the places in {{ file }} that read one object through two struct types ("views") whose fields
line up only while pointers are 4 bytes: a cast from one struct pointer to another, a call that
passes one struct where the callee takes another, or a `void *` the callee reads as another
struct. Decompiled C often describes an object once per function, as a byte array that skips to
the few fields that function touches (`u8 unk_00[0xC0]; Foo *unk_C0;`). On the original CPU
every view puts each field at the same offset. On a 64-bit host each pointer before a field
grows to 8 bytes, so the views disagree and read the wrong bytes. Give each object one struct
that describes it and make all its code use that struct, without changing a single byte of the
compiled game.

For each site:
1. Find the object and its real struct: the one it is allocated with (`sizeof` at an
   allocation), the one its creator fills in, or the one that names the most fields. A struct
   that is mostly byte padding is a view, never the real one.
2. Give the real struct every field the views name, at the same original offset: split its
   padding arrays around the field (`u8 unk_10[0x20]` becomes `u8 unk_10[0x8]; Foo *unk_18;
   u8 unk_1C[0x14];`), with the view's type and, unless the real struct already names that
   offset, the view's name. Its original size and every original offset stay the same.
3. Make the code that used a view use the real struct: parameter, local and return types,
   casts, and the member names at those uses. A function that takes `void *` and casts it gets
   the real struct pointer as its parameter where that compiles to the same code; otherwise it
   casts to the real struct.
4. Delete the views nothing uses any more.
A site that says "through the pointers at offset N" means the two structs point at different
types for one pointed-to object: give that object one struct the same way. A parameter declared
with the wrong struct (a `Task *` that every caller passes a `Sprites *`) gets the type
its callers pass. If code really keeps different objects in the same memory at different times,
make that memory a union in the real struct, or leave the site and say why.

What you may change:
- Struct definitions in {{ file }} and in headers (move one into a header the users already
  include when several files need it).
- Parameter, local, global and return types, casts, and member names at uses of a view, in
  {{ file }} and in the other `.c` files that use the same objects.

What you may not change:
- Names of functions, globals, or fields of real structs that other code already uses.
- Control flow, formatting, or code unrelated to a site.
- New files: put structs in existing files.

How to work:
1. For each site, read both structs and every function that touches the object (grep the whole
   repo for the struct names and the functions in the site).
2. Before you change a header, grep for every user of what you change.
3. Run `./check` (give the command a 10 minute timeout) after each group of changes. It
   compiles {{ file }}, every other C file you changed and every C file that includes a header
   you changed, requires identical objects, and lists the view sites left in {{ file }}. When it
   reports a change, the offsets or types you gave a field are wrong: fix or undo that edit.

Use Read, Grep and Glob to study the repo. Edit only {{ file }}, headers, the other `.c` files
named above, NOTES.md and SUMMARY.json.

When done, `./check` must pass. Write SUMMARY.json:
{"fixed": <sites removed>, "left": ["file:line, why it stays"], "notes": "..."}

Run ./check exactly as `./check`: no `cd`, pipes, redirections or arguments; any other
Bash command is denied.
