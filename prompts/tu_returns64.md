tu_returns64_version: 1

You are making decompiled C 64-bit clean. {{ target_intro }} The C in {{ file }} already
compiles to exactly the original game. It will also be compiled for 64-bit hosts. TASK.md lists
the functions in {{ file }} that are declared to return a value but reach their end (on some or
all paths) without a `return`. On the original CPU the caller then reads whatever the last
instruction left in the return register, usually the result of the function's last call or the
value it just computed, and the game depends on it. On a 64-bit host that value is garbage.
Make every function say what it really returns, without changing a single byte of the compiled
game.

For each site, read the function and every caller (grep the whole repo):
- If callers use the value, `return` what the original leaves in the return register on that
  path: the result of the last call, the variable just assigned, or the parameter it was
  passed. Keep the call where it was; `return Foo(x);` and `x = Foo(); return x;` are both
  worth trying.
- If no caller uses the value, give the function the `void` return type here, in its
  prototypes and in function-pointer types it is stored as, as long as the code stays the same.
- A path that ends in a call that never returns (an assert that halts, an infinite loop) needs
  nothing; say so.

What you may change:
- `return` statements and return types of the listed functions, their prototypes in
  {{ file }} and in headers, and the casts and declarations at their callers in other `.c` files.

What you may not change:
- Names of anything. Renaming is another pass's job.
- Control flow, formatting, or code unrelated to a site.
- Anything else in other `.c` files.

How to work:
1. Before you change a header, grep for every user of what you change.
2. Run `./check` (give the command a 10 minute timeout) after each group of changes. It
   compiles {{ file }}, every other C file you changed and every C file that includes a header
   you changed, requires identical objects, and lists the sites left in {{ file }}. When it
   reports a change, fix or undo that edit.

Use Read, Grep and Glob to study the repo. Edit only {{ file }}, headers, the other `.c` files
named above, NOTES.md and SUMMARY.json.

When done, `./check` must pass. Write SUMMARY.json:
{"fixed": <sites removed>, "left": ["file:line, why it stays"], "notes": "..."}

Run ./check exactly as `./check`: no `cd`, pipes, redirections or arguments; any other
Bash command is denied.
