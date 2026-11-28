# Evaluation run 20261128-202938-8421c5

Mode: live  Model: alibaba_coding_plan/qwen3.8-flash  Tacit 1.0.33

Infrastructure failures are plumbing failures, counted apart from task failures. Splits are never merged.

## held_out

- tasks: 2
- solved: 2
- infrastructure failures: 0
- task failures: 0
- uncached tokens per solve: 10468.0
- wall seconds per solve: 13.26

## tuning

- tasks: 4
- solved: 3
- infrastructure failures: 0
- task failures: 1
- uncached tokens per solve: 13363.7
- wall seconds per solve: 15.96

## Rows

| task | split | class | solved | infra | tokens | wall s |
|---|---|---|---|---|---|---|
| write-greeting | tuning | feature | yes | no | 4630 | 5.055 |
| fix-off-by-one | tuning | bugfix | yes | no | 22051 | 28.332 |
| rename-helper | tuning | refactor | yes | no | 13410 | 14.496 |
| infra-provider-down | tuning | conformance | no | no | 7362 | 8.354 |
| docs-note | held_out | documentation | yes | no | 10540 | 14.312 |
| research-summary | held_out | research | yes | no | 10396 | 12.207 |

Raw artifacts: each task's workdir, result row and manifest live beside this report, inspectable as-is.
