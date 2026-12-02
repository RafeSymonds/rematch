tu_calls64_version: 1

You are making decompiled C 64-bit clean. {{ target_intro }} The C in {{ file }} already
compiles to exactly the original game. It will also be compiled for 64-bit hosts. TASK.md lists
the places a 64-bit compiler reports where a function is cast to an incompatible function type
and called (or stored and called later). On the original CPU such a cast can work by accident:
arguments the C never names stay in the argument registers and flow into the callee, and a
function declared `void` leaves a value in the return register that the caller reads. On a
64-bit host these calls pass garbage or read garbage. Make every call say what really passes and
what really comes back, without changing a single byte of the compiled game.

Typical fixes:
- A function declared `void` whose callers cast it to return a value: give it its real return
  type and `return` the value it computes (often the result of its last call), then drop the
  casts at its callers.
- A function declared with no parameters (or fewer) that passes its own arguments through to
  another function: give it the parameters it really receives (other files' prototypes and its
  callers show them) and pass them explicitly.
- A call through a cast that adds or drops parameters: call the function with its real type and
  the real arguments.
- A function stored in a table or passed as a callback of another type: give it the callback's
  signature when the code stays identical; otherwise make the table's type match the function.

What you may change:
- Declared parameter and return types of functions, their prototypes in {{ file }}, in headers,
  and in other `.c` files (local prototypes, definitions, calls), and the casts at their calls.
- `return` statements that hand back a value the function already computes.

What you may not change:
- Names of anything. Renaming is another pass's job.
- Control flow, formatting, or code unrelated to a site.
- Anything else in other `.c` files.

A cast that changes only an integer width of a return value or parameter is fine on 64-bit
hosts and is not reported. A site you cannot fix with identical code stays as it is; say why.

How to work:
1. For each site, read the function being cast and every place that declares or calls it (grep
   the whole repo). Work out what the original code passes in each register and returns.
2. Before you change a header, grep for every user of what you change.
3. Run `./check` (give the command a 10 minute timeout) after each group of changes. It
   compiles {{ file }}, every other C file you changed and every C file that includes a header
   you changed, requires identical objects, and lists the sites left. When it reports a change,
   fix or undo that edit. Try another natural spelling (a local variable, argument order, a
   `return` of the call) before giving up on a site.

Use Read, Grep and Glob to study the repo. Edit only {{ file }}, headers, the other `.c` files
named above, NOTES.md and SUMMARY.json.

When done, `./check` must pass. Write SUMMARY.json:
{"fixed": <sites removed>, "left": ["file:line, why it stays"], "notes": "..."}

Run ./check exactly as `./check`: no `cd`, pipes, redirections or arguments; any other
Bash command is denied.
