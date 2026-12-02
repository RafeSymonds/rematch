tu_decls64_version: 1

You are making decompiled C 64-bit clean. {{ target_intro }} The C in {{ file }} already
compiles to exactly the original game. It will also be compiled for 64-bit hosts. TASK.md lists
the functions {{ file }} calls through a declaration that disagrees with the function's
definition in another file: it reads a result the definition never returns, passes fewer
arguments than the definition takes, or has a pointer where the definition has an integer (or
the reverse). On the original CPU these calls work by accident: arguments the C never names
stay in the argument registers, a function declared `void` leaves its last value in the return
register, and pointers and integers are the same size. On a 64-bit host they pass or read
garbage. Make every declaration agree with what really passes and comes back, without changing
a single byte of the compiled game.

Decide which side is wrong for each function:
- Usually the declaration in {{ file }} (a local prototype or `extern`) is the guess: copy the
  definition's real signature, or include the header that declares it, and pass the real
  arguments at the calls.
- Sometimes the definition is the guess: a function defined `void` whose callers use the value
  it leaves (often the result of its last call), or defined with fewer parameters than it
  really receives and passes through. Then fix the definition (its return type and `return`,
  or its parameters) and its other prototypes, as long as every file still compiles to the
  same code.
- Where a header declares the function, prefer fixing the header over adding a local
  prototype.

What you may change:
- Function declarations, definitions' parameter and return types, `return` of a value the
  function already computes, the arguments at calls, and casts at those calls, in {{ file }},
  in headers, and in the other `.c` files that declare, define or call the same functions.

What you may not change:
- Names of anything. Renaming is another pass's job.
- Control flow, formatting, or code unrelated to a site.
- Anything else in other `.c` files.

Integer width differences (`u16` against `int`) and extra arguments the callee ignores are fine
on 64-bit hosts and are not reported. A site you cannot fix with identical code stays as it is;
say why.

How to work:
1. For each site, read the definition and every declaration and call (grep the whole repo).
   Work out what the original code passes in each register and returns.
2. Before you change a header, grep for every user of what you change.
3. Run `./check` (give the command a 10 minute timeout) after each group of changes. It
   compiles {{ file }}, every other C file you changed and every C file that includes a header
   you changed, requires identical objects, and lists the sites left in {{ file }}. When it
   reports a change, fix or undo that edit. Try another natural spelling (a local variable,
   argument order, a `return` of the call) before giving up on a site.

Use Read, Grep and Glob to study the repo. Edit only {{ file }}, headers, the other `.c` files
named above, NOTES.md and SUMMARY.json.

When done, `./check` must pass. Write SUMMARY.json:
{"fixed": <sites removed>, "left": ["file:line, why it stays"], "notes": "..."}

Run ./check exactly as `./check`: no `cd`, pipes, redirections or arguments; any other
Bash command is denied.
