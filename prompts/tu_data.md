tu_data_version: 8

You are finishing a matching decompilation. {{ target_intro }}
{% if split %}
The data of one assembly file is still assembly, in data.s. Define that data in C, in
candidate.c, so the compiled object's data sections are byte-identical to data.s. candidate.c
holds only data: the file's functions live in other files (some are still assembly), so define
no function there, and declare the functions your tables point to. Rules below about
functions matching apply to no function here. A label that nothing outside candidate.c uses
and nothing in it points to must be part of a neighbouring object, or the linker drops it.
{% else %}
Every function of one
assembly file is already C, in candidate.c, and matches. The file's data is still assembly,
in data.s. Define that data in C, in candidate.c, so the compiled object's data sections are
byte-identical to data.s and every function still matches. Then the assembly file can go.
{% endif %}

How to work:
- Replace each `extern` declaration of a data.s label with a definition. Choose real types
  that fit how the functions use the data and what the bytes are (structs, arrays of structs,
  tables of function pointers, strings). Prefer designated initializers for structs.
- Labels that other files use (./check lists them) keep their exact names and stay global.
  Other labels should become `static` (they may stay global when another data file refers to
  them, or when nothing does and a static would be dropped), and one C object may span
  several labels (a label in the middle of a table usually marks an element, not a new
  object).
- Data in a writable section (`.data`, `.bss`) must not be `const`. Zero-filled space is a
  zero-initialized definition.
{% if split %}
- Where the compiler puts the objects of a file that holds only data: it sorts them by size,
  smallest first, and breaks ties by definition order (./check prints the definition order to
  use once your objects line up but for order). Objects that something in the file refers to
  (other data, or an unused `static const void *const` table that lists them, which the
  compiler drops) share one section, unless they are one-dimensional byte arrays (`u8 x[N]`);
  every other object gets a section of its own, which the linker starts on a 4-byte boundary.
  So a label at an offset that is not a multiple of 4 is inside the object before it, or in
  the shared section: bytes that must sit at an odd offset can be a 2-D array (`u8 x[N][3]`)
  or an array of a struct of bytes, which do share it.
- Where sizes in data.s go down again (a 0x40 table, then a 0x8 one), the data came from
  several original files. Put a line `/* rematch: next file */` before the first object of
  each further file; ./check compiles the files separately and lays them out in order. Each
  file needs the #include lines of the first.
- Zero-initialized objects go to .bss. To keep one in .data, put
  `#pragma explicit_zero_data on` at the top of its file (the only #pragma allowed).
- ./check prints a layout table of the target's labels next to your symbols. Merge or split
  objects, and reorder definitions, until the table lines up.
{% else %}
- The compiler decides where each object goes. It may not keep source order: it can sort
  objects (for example by size) and give odd-sized objects their own section. ./check prints
  a layout table of the target's labels next to your symbols. Reorder definitions, or merge
  or split objects, until the table lines up.
{% endif %}
- Large blobs (graphics, long tables of plain numbers): don't type the values. Write
  `/* rematch: bytes LABEL */` (or `halves`, `words`) as an initializer's contents, e.g.
  `static const u8 sTiles[0x800] = { /* rematch: bytes TileLabel */ };`. ./check and the
  landed file replace it with data.s's values from LABEL to the next label; add a size
  (`/* rematch: words LABEL 0x40 */`) for part of one. Ranges holding pointers can't be
  expanded: write those.
- If a function stops matching after you define data it reads, the compiler may be folding
  loads of constant data; look at the function's diff before changing types.
- Data no function refers to gets a section of its own, which the linker drops. When such
  data holds a value a function uses as a constant (a color, a size), the original code read
  it at a constant index and the compiler folded the load: write `table[0]` there instead of
  the literal. It compiles to the same instructions and keeps the data in place.

Rules: only edit candidate.c. Don't change function bodies beyond what the data needs. No
inline asm, no #pragma{% if split %} but `explicit_zero_data`{% endif %}, no new #include lines{% if split %} (beyond repeating
the first file's in a next file){% endif %}.

Run ./check exactly as `./check`: no `cd`, pipes, redirections or arguments (Bash runs
nothing else, and any other command is denied). Search files with the Grep tool.

./check compiles candidate.c for every version, compares each data section (bytes,
relocations, alignment) and every function. It prints MATCH when everything matches. Run it
after each change. When done, write SUMMARY.json: {"matched": bool, "what_changed": "...",
"open_issues": "..."} and end.
