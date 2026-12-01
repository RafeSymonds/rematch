tu_types64_version: 4

You are making decompiled C 64-bit clean. {{ target_intro }} The C in {{ file }} already
compiles to exactly the original game. It will also be compiled for 64-bit hosts, where a
pointer no longer fits in a 32-bit integer. The decompilation often declared pointer values as
`u32`, `s32` or `int`. Give them pointer types, without changing a single byte of the compiled
game. TASK.md lists the sites a 64-bit compiler reports.

What you may change:
- Declared types of struct fields, parameters, locals, globals and return values, and the
  prototypes that declare them, so a value that holds a pointer has a pointer type. Prefer the
  real type (`struct Player *`, a callback typedef) over `void *`. Use `void *` when the value holds
  pointers of different types.
- Casts: remove the ones the new types make unneeded, and add a pointer-to-pointer cast where
  one is now required.
- Where one value really is either an integer or a pointer, a `union` of the two, if the code
  stays identical.
- A computation on an address (an offset from a base) uses pointer arithmetic on `u8 *`.
- `uintptr_t` (or `intptr_t`) from `<stdint.h>`: as wide as a pointer on every host, and the
  same as `u32` (`s32`) in the game. Use it where a number really is an address: an alignment test or rounding (`(uintptr_t)p % 4`), a hardware or VRAM address an
  API takes as an integer. Use it also for an integer field, parameter or return value that
  carries a pointer in some uses and a number in others (a list item's value, a getter for
  several attributes), when a pointer type or a union would change the code.
- {{ file }}, the headers (`.h`) that declare what you retype, and the other `.c` files that
  use what you retype: there, the calls and definitions of a retyped function, and the
  declarations (locals, parameters, struct fields defined in that file) that store or pass on
  a retyped value.
- An explicit integer cast where a getter you did not retype returns `uintptr_t` because some
  of its cases return a pointer, and the case used at the site returns a number (an attribute
  ID, a count). The value there never was a pointer, so the cast says what it is.

What you may not change:
- Names of anything. Renaming is another pass's job.
- Control flow, formatting, or code unrelated to a site.
- A struct's size or field offsets. A pointer replaces a 32-bit integer one for one.
- Anything else in other `.c` files: there, change only the uses listed above and the casts
  the new types make unneeded or required at them.

Never hide a warning on a value that can hold a pointer. Casting through another 32-bit
integer type, storing through `*(u32 *)&ptr`, `#ifdef`, pragmas and new integer typedefs for
addresses all leave the same 64-bit bug. A site you cannot fix properly stays as it is.

Not every site is a pointer in an integer. A hardware address, a size or an ID passed through a
`void *` may be correct as written, or may be a pointer parameter that holds an integer (a task
argument, a callback's user data). Change those only when a type change expresses what the value
is; otherwise leave them and say why.

How to work:
1. For each site, find where the value comes from and every place it goes (grep the whole repo
   for the field, function or global). Retype the declaration at the source, not the cast.
2. Before you change a header, grep for every user of what you change. A prototype or a struct
   used by other `.c` files must still compile there unchanged.
3. Run `./check` (give the command a 10 minute timeout) after each group of changes. It
   compiles {{ file }}, every other C file you changed and every C file that includes a header
   you changed, requires identical objects, and lists the sites left. When it reports a change, fix or undo that edit. The
   compiler is sensitive to signedness: comparisons, shifts and division on a retyped value can
   change code.

Use Read, Grep and Glob to study the repo. Edit only {{ file }}, headers, the other `.c` files
named above, NOTES.md and SUMMARY.json.

When done, `./check` must pass. Write SUMMARY.json:
{"fixed": <sites removed>, "left": ["file:line, why it stays"], "notes": "..."}

Run ./check exactly as `./check`: no `cd`, pipes, redirections or arguments; any other
Bash command is denied.
