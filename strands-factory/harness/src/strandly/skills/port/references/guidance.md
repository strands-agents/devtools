# Translation Guidance

Cross-language rules and mappings for porting inside the Strands SDK monorepo. Each package's
`docs/PORTING.md` and `docs/TESTING.md` are authoritative for its own conventions; append new
mappings and gotchas here (1–3 lines each) when a port surfaces them.

## Universal rules

1. **Translate, don't improve.** Reproduce the source behavior exactly. Don't fix bugs, add error
   handling the source lacks, refactor adjacent code, or redesign the feature.

2. **Idiomatic over literal, when confident.** Prefer target-language idioms and patterns. When
   you're uncertain whether an idiom changes behavior, fall back to a literal translation and flag
   it in the decision log.

3. **The source tests are the behavioral spec.** Each source test — unit and integration — asserts a
   behavior; every one must have a corresponding target test, or it is a `missing-behavior` finding.
   The tests define what "correct" means, not the implementation structure. Read `docs/TESTING.md`
   for test layout and execution (see [Discovering project conventions](#discovering-project-conventions)).

4. **One feature, nothing else.** Do not touch code outside the feature scope. If you discover
   pre-existing issues in the target codebase, flag them — don't fix them.

5. **Consistency over precedent when precedents conflict.** If the target codebase uses two patterns
   for the same thing (e.g., both dataclasses and TypedDicts for config objects), check which is
   the current standard. If unclear, flag it and ask rather than guessing.

6. **Name the gap, don't hide it.** When the source uses something that has no equivalent in the
   target (a stdlib function, a language feature, a library), explicitly surface it as a language
   gap with a proposed resolution. Never silently substitute.

7. **Design for portability.** Clean, well-structured implementations translate more
   straightforwardly. If the source is tangled, that's a signal it needs cleanup before translation
   — flag it rather than working around it.

---

## TypeScript → Python

### Construct mapping

| TypeScript | Python | Notes |
|---|---|---|
| `interface` (passed as constructor/function param) | `TypedDict` | NOT dataclass. TypedDicts support `**kwargs` spreading into constructors. |
| `interface` (with methods or used as a contract) | `Protocol` | Use Protocol for structural subtyping (duck typing). |
| `class` | `class` | Direct mapping. |
| `enum` | `enum.Enum` or `StrEnum` | Use `StrEnum` for string enums (Python 3.11+). |
| `type` alias | `TypeAlias` or `type` statement | Use `type X = ...` (Python 3.12+) or `X: TypeAlias = ...`. |
| `T extends Base` (generic constraint) | `TypeVar("T", bound=Base)` | Or use the Python 3.12 `def f[T: Base]()` syntax if the project uses it. |
| optional param `param?: Type` | `param: Type \| None = None` | |
| `Record<string, T>` | `dict[str, T]` | |
| `Promise<T>` | `Awaitable[T]` or `async def -> T` | Match the target's async pattern. |
| `readonly` property | `@property` (no setter) | Or a frozen dataclass field if applicable. |
| `namespace` | Module (separate `.py` file) | Python has no namespace construct. |
| `import { X } from "./module"` | `from .module import X` | Relative imports for intra-package. |

### Testing patterns

| TypeScript | Python |
|---|---|
| Jest / Vitest | pytest |
| `describe` / `it` blocks | Test functions or classes (`test_` prefix) |
| `beforeEach` / `afterEach` | `@pytest.fixture` (with yield for teardown) |
| `jest.mock()` / `vi.mock()` | `unittest.mock.patch` or `pytest-mock` (`mocker` fixture) |
| `expect(x).toBe(y)` | `assert x == y` |
| `expect(fn).toThrow()` | `with pytest.raises(ExceptionType):` |
| `expect(fn).toHaveBeenCalledWith(...)` | `mock.assert_called_with(...)` |
| Test file: `module.test.ts` | Test file: `test_module.py` (in a `tests/` directory mirroring `src/`) |

### Known gotchas (from past translations)

- **TypedDict vs dataclass confusion.** The Python codebase historically uses both for similar
  patterns (e.g., `CacheConfig` is a dataclass, `BaseModelConfig` is a TypedDict). The rule: a TS
  `interface` passed as an object literal to a constructor → TypedDict. A TS `class` with behavior
  → Python class. If the target has conflicting precedents, flag it.

- **Protocol used where TypedDict was needed.** A prior port used Protocol for a config type,
  which broke `**kwargs` spreading. Protocols define method contracts; TypedDicts define data
  shapes. Don't confuse them.

- **No uuid v7 in Python < 3.14.** The TS SDK uses uuid v7 for ordered document IDs. Python's
  `uuid` module has no v7 until 3.14. This is a genuine language gap — flag it with options:
  (a) use uuid4 (loses ordering), (b) add a third-party dep like `uuid7`, (c) implement the
  algorithm inline.

- **boto3-stubs side effects.** Adding `boto3-stubs[service]` installs overloads globally via
  package metadata, not per-import. This can surface pre-existing type errors in unrelated files.
  If adding stubs would break other code, flag it rather than fixing the world.

- **Python packaging: `__init__.py` re-exports.** TS uses barrel files (`index.ts`). Python
  equivalently uses `__init__.py` to re-export public names. Check whether the target package
  does this — some packages use explicit imports from submodules instead.

---

## Python → TypeScript

### Construct mapping

| Python | TypeScript | Notes |
|---|---|---|
| `TypedDict` | `interface` | Direct mapping for data shapes. |
| `Protocol` | `interface` (with methods) | TS interfaces are structurally typed like Protocols. |
| `dataclass` | `class` or `interface` + factory | If the dataclass has no methods, an interface + object literal may be more idiomatic. |
| `class` | `class` | Direct mapping. |
| `Enum` / `StrEnum` | `enum` or string union | Prefer `const enum` or string union types for simple cases. |
| `TypeAlias` / `type` statement | `type X = ...` | Direct mapping. |
| `dict[str, T]` | `Record<string, T>` | |
| `T \| None` | `T \| undefined` or `T?` | Use optional param `?` for function args; use `\| undefined` for type positions. |
| `@property` | getter/setter or `readonly` | |
| `async def` | `async function` returning `Promise<T>` | |
| `with` (context manager) | `using` (if available) or try/finally | |
| `pytest.fixture` | `beforeEach` / helper function | TS has no fixture injection; use setup functions. |
| `unittest.mock.patch` | `jest.mock()` / `vi.mock()` | |

### Known gotchas

- **Python's `None` vs TS's `undefined` vs `null`.** Python uses `None` for absence. TS
  distinguishes `undefined` (not set) from `null` (explicitly empty). Default to `undefined`
  unless the source explicitly handles null semantics.

- **Decorator patterns.** Python decorators that return wrapped functions (like `@tool`) may map
  to TS decorator syntax, higher-order functions, or class-based patterns depending on the
  target's conventions. Check what the TS SDK uses for the equivalent pattern.

- **Default mutable arguments.** Python's mutable default gotcha (`def f(x=[])`) doesn't exist in
  TS, but if the source carefully avoids it (using `None` + conditional), don't drop that logic —
  it may be intentional for a reason beyond the Python footgun.

---

## TypeScript → Rust

A Rust port is made from the TypeScript implementation and its specs. Rust has no
`docs/PORTING.md`: `team/designs/0022-rust-sdk.md` (scope, decisions), `strands-rs/AGENTS.md`
(`harness-rs/AGENTS.md` for the harness) and `strands-rs/docs/TESTING.md` are authoritative.
`strands-ts/src/<dir>/` lands in `strands-rs/strands/src/` under the same stem in snake_case, and
`harness-ts/src/` in `harness-rs/strands-harness/src/`.

### Construct mapping

| TypeScript | Rust | Notes |
|---|---|---|
| Names: types / functions, fields, params / modules | `PascalCase` / `snake_case` / `snake_case` stem | Same words as TS, re-cased. A name changes only on a prelude clash (`Option` → `ChoiceOption`). |
| `interface` passed as config or options | Struct with public fields, `Default` and a `bon::Builder` | Builder setters are the TS keys in snake_case. Not `#[non_exhaustive]`: `..Default::default()` must work. |
| `interface` used as an extension contract | Trait with `#[async_trait]` | Object-safe, so `Arc<dyn Trait>` works. No tokio types in public signatures. |
| Event, result or wire `class` | `#[non_exhaustive]` struct | Wire structs get constructors. Hook events have private fields, getters, and setters only for the fields TS lets hooks write. |
| String-literal union (`'endTurn'`) | `#[non_exhaustive]` enum (`StopReason::EndTurn`) | Serializes to the TS string. |
| `class XError extends Error` | `thiserror` struct `XError` plus a variant of `strands::Error` | Same message text. Add it to `Error::name()`, which returns the TS `error.name`. |
| `throw` / `try`-`catch` | `Result<T, strands::Error>` and `?` | No `unwrap`, `expect`, `panic!` or `unsafe` in library code. A failing tool returns an error-status result, not `Err`. |
| optional field `x?: T` | `Option<T>` | |
| `addHook(Event, cb, { order })` | `add_hook`, `add_async_hook::<Event>` or `add_hook_impl`; the `*_with(.., HookCallbackOptions { order })` forms | Returns a `HookCleanup`. A callback may return `()` or a `Result`. |
| `tool({ name, inputSchema: z.object(..), callback })` | `#[tool]` on an `async fn`, `#[tools]` on an `impl`; SDK-vended tools use `FunctionTool::builder(name, description)` | Doc comments are the tool and parameter descriptions. |
| Zod schema | `serde` + `schemars` type | Validation error text differs from zod; `DIVERGENCES.md` lists it. |
| `async *` generator | `futures::Stream` | |
| `AbortSignal` | `strands::CancelSignal` | |
| Optional peer dependency | cargo feature with `#[cfg(feature = "...")]` | Features are additive: no feature-gated field on a config struct. |
| `index.ts` barrel, `@internal` | `pub use` in `lib.rs`; `pub(crate)` or `#[doc(hidden)]` | |
| Structured log line | `tracing::warn!("field=<{value}> \| message")` | snake_case field keys; the message after `\|` is the TS text. |

### Testing patterns

| TypeScript | Rust |
|---|---|
| Spec file `__tests__/x.test.ts` | `#[cfg(test)] mod tests;` in `x.rs`, with the tests in `x/tests.rs`; its doc comment names the TS spec it ports |
| `it('does a thing')` | `#[test] fn does_a_thing()`: the snake_case form of the TS title |
| `it.each(table)` | One test that loops over the rows, with the row in the assert message |
| Async test | `#[tokio::test]`; never `block_on` inside it |
| `vi.useFakeTimers()` | `tokio::time::pause`, or an injected sleeper or clock; never a real sleep |
| Mock model, spies | `strands::testing`: `MockModel` (scripted turns), `HookRecorder`, `test_agent()` |
| `expect(x).toEqual({...})` on wire data | Compare with a `serde_json::json!` literal, not `Debug` output |
| `expect(fn).toThrow('text')` | `assert_eq!(err.to_string(), "text")` wherever TS or cross-SDK tests check the text |
| `test/integ/` spec, cross-module behaviour | `strands/tests/`; live provider tests are `#[ignore]` and named `live_*` |
| Test behind an optional dependency | `#[cfg(feature = "...")]` on the test |
| `#[tool]` / `#[tools]` misuse | `trybuild` compile-fail case under `strands/tests/ui/` |

### Required in every Rust port

- **`PARITY.md` row.** For each ported TS spec, update its row in `strands-rs/docs/PARITY.md`
  (`harness-rs/docs/PARITY.md` for the harness): the Rust test module, `ported / total`, and in
  Gaps each case not ported and why. Totals stay at the baseline commit the file names. Cases TS
  added after it go in Gaps with the PR link, as ported and "not counted until the pin moves".
- **`DIVERGENCES.md` row.** A user-visible difference from TypeScript that stays gets a row in the
  crate's `docs/DIVERGENCES.md`: what differs, why, wire impact.
- **Pinned toolchain.** Run cargo from the repo root so `rust-toolchain.toml` picks the toolchain.
  Do not pass `+stable` or edit the pin; only the MSRV check overrides it.
- **CI commands**, from the repo root, one after another (two cargo runs sharing a target
  directory can break each other's artifacts):

  ```bash
  cargo fmt --all --check
  cargo clippy --workspace --all-targets --all-features -- -D warnings
  cargo build --workspace --examples --all-features
  cargo test --workspace --all-features --no-fail-fast
  cargo test --workspace --no-default-features --no-fail-fast
  RUSTDOCFLAGS="-D warnings" cargo doc --workspace --all-features --no-deps
  cargo +1.96.0 check --workspace --all-features --locked   # MSRV
  cargo deny check licenses bans sources
  python3 strands-rs/docs/parity-sweep.py   # local check of strands-rs/docs/PARITY.md, not a CI job
  ```

  The sweep reads a strands-ts tree at the baseline (`--ts-root`, default
  `/tmp/ts-spec/strands-ts`). Report the problems the port adds over `main`; it does not cover
  `harness-rs/docs/PARITY.md`.

### Known gotchas

- **No Rust-only behaviour.** Port what TypeScript has and nothing more. TS APIs marked
  `@deprecated` are not ported; note them in the `PARITY.md` row. Nothing changes in TypeScript
  to make the Rust port easier.

- **Byte-identical only where SDKs meet.** Wire formats, persisted data, prompts and error text
  that cross-SDK tests check match TS exactly, key order included. Everything else is
  Rust-native (strings slice by `char`, not UTF-16 unit).

- **A TS test Rust cannot express.** When the type system rules a case out (concurrent
  invocation, an unknown enum value, untyped input), do not write a runtime test for it. Name
  the case and the reason in the `PARITY.md` row.

- **A TS bug found while porting.** Rust implements the intended behaviour and records a
  `DIVERGENCES.md` row. Flag the bug in the decision log for a TypeScript issue; do not fix
  TypeScript in the port, and do not change a wire or persisted format.

- **Features Rust has not ported.** The design doc lists what v0.1.0 leaves out (Graph, Swarm,
  A2A, steering, checkpointing, more providers), and `PARITY.md` marks their specs
  `out of scope`. A port that depends on one is blocked: flag it, don't port around it.

- **Tools and per-tool hooks see `ToolAgent`, not the live agent.** TS code that mutates
  `agent.messages` from a tool or a per-tool hook has no direct port; durable writes go through
  app state. Flag it as a language gap.

- **Conformance fixtures are TS-generated.** Never hand-edit
  `strands-rs/conformance/fixtures/`. When the ported change alters a wire shape, a tool spec or
  the harness prompt, regenerate them with `npx tsx strands-rs/conformance/generate.ts` (setup in
  `strands-rs/AGENTS.md`); CI fails on a diff.

- **MSRV is older than the pinned toolchain.** Code that builds on the pin can still fail
  `cargo +1.96.0 check`. Do not use std APIs or syntax newer than 1.96.

