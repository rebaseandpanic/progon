# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The client and the server are versioned separately; each has its own section and its own tags (`client-vX.Y.Z`, `server-vX.Y.Z`). How versions are chosen and releases are made: [RELEASING.md](RELEASING.md).

The id at the end of an entry, such as `(progon-24)`, is the task in [Skein](https://skein.net) ([GitHub](https://github.com/tryskein/skein)), the open-source task tracker for agents and people that progon is developed with.

## Client

### 0.38.1 - 2026-12-30

- Fixed: the SSH transport sends the entire request even when a slow peer takes more than one reply poll to read it. (progon-899)
- Fixed: text-only unittest reports retain inline results from an interrupted run after an earlier run in the same process printed its summary. (progon-884)
- Fixed: text-only unittest reports keep a modern test's bare failure after unrelated output that resembles joined legacy headers. (progon-882)
- Fixed: StrykerJS split planning can use broader legacy timings when a complete phase's saved coverage is stale. (progon-881)
- Fixed: text-only unittest reports retain an unnamed incomplete test when an interrupted stream ends with joined headers and no exit marker, and the verdict reports incomplete tests even if none passed. (progon-880)
- Fixed: StrykerJS split planning skips legacy timing estimates when a complete phase covers the whole selection, even when a smaller phase tested the same number of mutants. (progon-865)
- Fixed: text-only unittest reports retain an earlier test's pending result when a timeout leaves a joined standalone header at the end of the stream. (progon-864)
- Fixed: text-only unittest discovery puts legacy test descriptions in their module suites. (progon-863)
- Fixed: text-only unittest reports attribute inline legacy results to the following test when an interrupted run has no timeout marker. (progon-862)
- Fixed: `progon show <group> --infra` reads numeric unreadable-record counters stored as text and continues to show the other parts. (progon-861)
- Fixed: text-only unittest reports and live progress attribute results after inline legacy headers to the last test in the line. (progon-842)
- Fixed: StrykerJS uses tested mutants to check whether one can fit after setup and adjusts split sizing when earlier coverage is stale. (progon-848)
- Fixed: malformed cached diagnostics no longer interrupt `progon show <group> --infra` or `--build-log` for healthy parts. (progon-847)

### 0.38.0 - 2026-12-29

- Fixed: `progon list` shows unknown elapsed time when a cached report has a null duration. (progon-835)
- Fixed: `progon list` skips a run retired by cache cleanup between reading its plan and reading its report. (progon-829)
- Fixed: split mutation retries skip cached checkpoint metadata in deeply nested JSON and can reuse other checkpoints. (progon-826)
- Fixed: malformed cached image, export, VM, or runner diagnostics no longer hide healthy group parts. (progon-825)
- Fixed: StrykerJS split timing ignores saved rates that lack a measured or scheduled mutant count, while retaining known locations. (progon-830)
- Fixed: with a broader legacy measurement, StrykerJS split sizing scales narrow phase timings by the share of the current selection they represent. (progon-820)
- Fixed: StrykerJS keeps the single-mutant timeout warning when a complete phase's measured rate is higher than the blended split estimate. (progon-819)
- Fixed: StrykerJS split planning balances potential tests across parts when uncovered mutants cluster separately. (progon-811)
- Fixed: StrykerJS split sizing no longer charges uncovered mutants for tests when extrapolating an interrupted execution timing. (progon-810)
- Fixed: text-only unittest reports ignore unqualified standalone headers when naming results and timeouts and use only actual header shapes to check legacy class names. (progon-834)
- Fixed: text-only unittest reports distinguish custom failure headings starting with a test ID from that test's subtest failures. (progon-833)
- Fixed: text-only unittest reports keep a named test open when its opening line contains result-shaped output, so later bare results and subtests can still be attributed. (progon-823)
- Fixed: text-only unittest reports and live progress avoid assigning results to the wrong test when legacy headers share a line. (progon-822)
- Fixed: text-only unittest reports discard tentative parent results when subtest output or failure details establish a subtest outcome. (progon-821)
- Fixed: unittest discovery baselines match function-local classes across text-only and recorded results. (progon-818)
- Fixed: class and module fixture outcomes no longer count against the number of unittest test results expected from the text. (progon-817)
- Fixed: text-only unittest reports attribute dotted module import failures to the loader test before its failure details arrive. (progon-816)
- Fixed: text-only unittest reports keep distinct custom outcomes after an unfinished custom test when the run count corroborates them. (progon-815)
- Fixed: text-only unittest reports keep later subtests attached to their parent when ellipsis output intervenes. (progon-814)
- Fixed: standalone header-shaped output no longer takes a bare unittest result away from the open test. (progon-813)
- Fixed: damaged legacy mutation reports with readable project and kind metadata still mark acceptance history as unverifiable when the run plan cannot be read. (progon-797)
- Fixed: malformed cached mutant text, test details, stage log paths, or tool metadata, and deeply nested report JSON, no longer hide healthy group parts. (progon-802)
- Fixed: overflowing counts in legacy mutation reports no longer interrupt split checkpoint discovery or `progon list`. (progon-801)
- Fixed: `show --survived --new` keeps current survivors visible when the previous run's decoded report contains malformed mutant records. (progon-798)
- Fixed: text-only unittest reports use qualified headers and failure details to distinguish the next test from output, and omit unsupported active test IDs on timeout. (progon-794)
- Fixed: text-only unittest reports ignore indented log lines that do not name a subtest of the open test, and keep genuine subtests attached to their own parent. (progon-793)
- Fixed: text-only unittest reports prefer a bare result over result-shaped output and use the next test or run count to resolve an appended result when possible. (progon-792)
- Fixed: live unittest progress keeps the open test's name across ordinary ellipsis output before a bare result. (progon-790)
- Fixed: text-only unittest results with an unindented subtest suffix match their parent test in baseline comparisons. (progon-807)
- Fixed: legacy StrykerJS budget refusals no longer crowd out measured legacy timings that can supplement separate phase timings. (progon-806)
- Added: StrykerJS budget refusals expose the recommended split count or timeout increase in the JSON report. (progon-803)
- Fixed: StrykerJS split sizing distributes the projected cost of scheduled tests over the full mutant plan, so uncovered mutants do not inflate the estimate. (progon-796)
- Fixed: a complete StrykerJS phase timing for a small range can use a broader complete legacy measurement to estimate a larger selection. (progon-795)
- Group collection failures in `show --failed --json` distinguish unreadable cached reports, failed launches, and lost supervisors by `reason_code`. (progon-787)
- Fixed: a finished group part whose cached report cannot be accessed no longer hides healthy siblings. (progon-791)
- Fixed: malformed mutation records mark acceptance history as unverifiable even if their cached report declares completeness. (progon-772)
- Fixed: malformed cached stage reasons leave the other parts of a split group visible. (progon-771)
- Fixed: malformed cached test text, mutation locations or names, and elapsed times leave healthy group results visible. (progon-770)
- Fixed: overflowing counts in legacy mutation reports leave healthy group parts visible. (progon-769)
- Fixed: `show --survived --new` keeps current survivors visible when a malformed legacy report cannot be compared. (progon-768)
- Fixed: StrykerJS can reuse split history for selected files whose names begin with two dots. (progon-788)
- Fixed: a small complete StrykerJS phase timing no longer hides a broader legacy timing when the separate reference is partial. (progon-779)
- Fixed: with only legacy StrykerJS timings, split estimates use the sample that measured the most mutants as the reference. (progon-778)
- Fixed: StrykerJS split estimates rank budget projections by the mutants whose tests informed the projection and retain all mutant locations for splitting. (progon-777)
- Fixed: text-only unittest reports treat tab-indented bare result words as output, so they cannot end the open test. (progon-776)
- Fixed: text-only unittest reports retain quotes that are part of a test's skip reason. (progon-775)
- Fixed: text-only unittest reports retain the open test across ordinary ellipsis output when naming a later bare result or diagnosing a timeout. (progon-758)
- Fixed: malformed stage log tails no longer prevent a split group's summary from showing its other parts. (progon-745)
- Fixed: malformed legacy mutation reports mark accepted survivors' history as unverifiable, while healthy results remain viewable. (progon-744)
- Fixed: malformed tests, mutation counts and survivor file details no longer hide healthy group parts. (progon-743)
- Fixed: StrykerJS split estimates prefer separate phase timings that cover more mutants, including projections for the full historical plan. (progon-765)
- Fixed: when older StrykerJS timings qualify to estimate the unmeasured share of a run, the planner prefers the timing that measured the most mutants. (progon-748)
- Fixed: a StrykerJS split planned from saved mutant spans refuses a part if a selected source disappears before its snapshot is taken. (progon-746)
- Fixed: unittest discovery retains the active test in suite timeout diagnostics when test output resembles a test header. (progon-736)
- Fixed: StrykerJS split estimates keep a fully measured small legacy range from overriding a separate timing that measured more mutants. (progon-733)
- Fixed: on Python 3.14, mutation retries explain a matching checkpoint that cannot be searched. (progon-710)
- Fixed: mutation retries can use a retained completed-part checkpoint when the old results directory is inaccessible. (progon-709)
- Fixed: malformed stage or mutant records in a finished group part report a collection failure and preserve sibling results. (progon-708)
- Fixed: unittest discovery reports a suite timeout and gives the last active test as context when available. (progon-722)
- Fixed: gomutants fallback lists a conflicting exact completion as result lost when the kept outcome's reuse is ambiguous. (progon-729)
- Fixed: StrykerJS split estimates can use more complete runs to estimate the work left in a partly measured phase, accounting for setup once. (progon-711)
- Fixed: mutation retries explain when matching checkpoints could not be read and no fallback was usable. (progon-683)
- Fixed: mutation retries skip checkpoints that fail while reading and report failures writing the new snapshot. (progon-682)
- Fixed: repartitioned mutation retries explain when the snapshot limit prevented checkpoint reuse and still try matching exact checkpoints. (progon-679)
- Fixed: mutation split planning skips unsearchable past checkpoint directories and can still use accessible checkpoints. (progon-678)
- Fixed: an independent group reports a finished part with missing or malformed result sections as a collection failure and still shows its siblings' results. (progon-676)
- Fixed: gomutants fallback preserves unrelated fresh checkpoints when an uncheckpointed completion looks identical to a reused edit. (progon-702)
- Fixed: StrykerJS split estimates can use separate setup and execution times from interrupted parts with a recovered mutant plan. (progon-684)
- Fixed: StrykerJS split estimates prefer separate phase timings even when newer cached runs include setup in their durations. (progon-685)
- Fixed: gomutants fallback preserves fresh checkpoints when a baseline reuses the same edit as an uncheckpointed completion. (progon-681)
- Fixed: gomutants fallback reports the uncheckpointed outcome for an identical edit when fresh checkpoints distinguish it from the other completions. (progon-652)
- Fixed: gomutants fallback preserves fresh checkpoints for partly explained identical edits regardless of cache order. (progon-643)
- Fixed: a confirmed legacy gomutants baseline failure stays FAILED when an already started `--baseline-without` comparison reaches the run deadline. (progon-642)
- Fixed: legacy gomutants baseline diagnostics also stop children in other process groups of the diagnostic session before a baseline comparison. (progon-640)
- Fixed: StrykerJS split estimates count setup once per part when combining completed parts and budget refusals. (progon-646)
- Fixed: StrykerJS automatic splitting keeps one run and asks for a longer timeout when setup leaves too little time for one estimated mutant. (progon-649)
- Fixed: live Vitest, Jest and Node test progress keeps streaming when saving the failure list fails and publishes missed failures when writing recovers. (progon-647)
- Changed: live JavaScript progress batches snapshot writes during large runs and publishes pending updates during quiet periods and at the end of the stream. (progon-648)
- Fixed: group parts with nothing to mutate no longer displace measured runs in cache retention. (progon-629)
- Fixed: group summaries no longer infer why no mutants ran from incomplete mutation data. (progon-630)
- Fixed: mutation retries can use another matching checkpoint when a checkpoint is unreadable or exceeds the snapshot budget. (progon-639)

### 0.37.0 - 2026-12-28

- Added: `--group` runs independent profiles and kinds with per-part filters and quota waits, one compact summary and the worst exit code. (progon-93)
- Fixed: StrykerJS automatic splits use the setup time from a previous budget refusal and weigh partial timings by how much they measured. (progon-612)
- Fixed: gomutants and Cosmic Ray retries can keep the partition of a group whose only checkpoints came from completed parts. Image build or Git history changes permit repartitioning. (progon-613)
- Fixed: live JavaScript progress keeps streaming when publishing test counts fails and retries on a later test event or at the end of the run. (progon-614)
- Fixed: legacy gomutants baseline diagnostics stop remaining processes in their process group before another stage starts, including on BusyBox images. (progon-623)
- Fixed: a legacy gomutants baseline failure stays FAILED when its diagnostic exhausts the time available for `--baseline-without`. (progon-622)
- Added: gomutants cache recovery reports whether a refusal came from a missing or conflicting reuse count. (progon-621)
- Fixed: gomutants cache recovery retains confirmed baseline reuses when fresh checkpoints account for all identical console completions. (progon-616)
- Fixed: gomutants cache recovery leaves an unchanged outcome unlisted when more identical console completions exist than checkpoint entries. (progon-615)

### 0.36.0 - 2026-12-28

- Added: repeat an interrupted mutation run to reuse verified outcomes for the same source, selection, command and runner image. (progon-283)
- Fixed: `--split auto` estimates mutation speed from usable partial progress, including timed-out and cancelled runs. (progon-283)
- Added: StrykerJS can divide a single file by the recorded mutant spans and reuse checkpointed outcomes when the parts change. (progon-283)
- Added: StrykerJS can refuse an oversized part after the dry run and show how many parts the observed test duration calls for. (progon-283)
- Fixed: legacy gomutants baseline failures keep the FAILED verdict when the diagnostic rerun reaches the run deadline or stalls. (progon-254)
- Fixed: bounded cache cleanup reclaims independently expired raw results before standalone preservation, including when a standalone still holds raw files and no group is due. (progon-603)
- Fixed: live Playwright progress retries a failed update of its failure list on the next test event or at the end of the run. (progon-605)
- Fixed: interrupted gomutants baseline runs leave old outcomes unlisted when the console cannot distinguish mutators that made the same edit. (progon-608)
- Fixed: bounded cache cleanup reclaims expired raw results even when blocked standalone retirements consume the remaining time and no group is due. (progon-593)
- Fixed: live Playwright progress publishes complete failure lists while tests run and when retries clear all failures. (progon-592)
- Fixed: interrupted gomutants baseline runs report exact retests with conflicting cached outcomes as pending. Truncated previews leave outcomes unlisted when they make a retest or reuse ambiguous. (progon-591)
- Fixed: mutation split planning and timeout warnings handle timing estimates that exceed the representable range. (progon-570)
- Fixed: bounded cache cleanup reclaims raw results when standalone runs cannot be retired because timing or evidence preservation fails. (progon-571)
- Fixed: live JVM progress publishes complete failure lists while tests run and when retries clear all failures. (progon-572)
- Fixed: gomutants cache recovery detects a positive reuse count even when every checkpoint entry appears to have been retested. (progon-573)
- Fixed: gomutants cache recovery leaves shared-preview outcomes unlisted when an interrupted checkpoint cannot establish the latest result for an edit. (progon-574)
- Added: gomutants cache recovery records how many console completions could not be matched to a distinct edit or a fully evidenced group. (progon-584)
- Fixed: the `--top-root` acceptance run uses a fast drain when supported and shows how to check the drain state after a timeout. (progon-589)

### 0.35.0 - 2026-12-26

- Fixed: automatic and low-space cache cleanup reclaim eligible standalone runs before scanning the reports used for split-run comparisons. (progon-547)
- Fixed: split planning ignores a timing archive nested beyond the JSON decoder's limit and can still use timings from live cache entries. (progon-548)
- Fixed: `progon top --json` keeps reporting the week when pooled wait counts exceed the decimal integer conversion limit. (progon-546)
- Added: image-stage reports distinguish an expired recovery probe after a lost folder upload reply from ordinary session loss. (progon-555)
- Fixed: gomutants cache recovery keeps the results of a fully retested group of edits with the same console preview. (progon-440)

### 0.34.1 - 2026-12-25

- Fixed: `progon clean --dry-run` accounts for a blocked timing archive and leaves the cache untouched. (progon-538)
- Fixed: cache cleanup rebuilds invalid split timing history so eligible runs can be retired. (progon-531)
- Fixed: automatic cache cleanup reclaims expired raw results before reading comparison reports that could exhaust its time budget. (progon-530)
- Fixed: the backoff progress log and quota-wait acquire diagnostics include the configured VM host. (progon-537)
- Fixed: `progon top` keeps weekly capacity and its bars when large signed VM contributions sum to a finite total. (progon-515)
- Fixed: `progon stats --full` marks out-of-range VM capacity or peak values as unavailable while keeping other measurements. (progon-512)
- Fixed: `progon stats` keeps reporting when a pooled count exceeds the decimal integer conversion limit. (progon-511)
- Fixed: `progon top` keeps the partial-day marker when a weekly row only has a quota wait measurement. (progon-510)
- Fixed: `progon top` marks out-of-range folded grant resources as unavailable and keeps showing other rows. (progon-509)
- Fixed: the client retries transient poll failures when recovering an image stage after a lost folder upload reply. (progon-523)

### 0.34.0 - 2026-12-25

- Fixed: `progon.pyz` exits with retry advice when an update replaces it with an incompatible archive during startup. (progon-173)
- Fixed: cache cleanup resumes interrupted group retirements without ranking pending parts as standalone runs. (progon-169)
- Fixed: raw cache cleanup keeps project files copied before a collection was interrupted. (progon-163)
- Fixed: `progon clean --dry-run` keeps runs whose evidence destination has a detectable permission or path problem. (progon-162)
- Fixed: run progress, quota messages, summaries, show and status display the configured VM host beside its label. (progon-160)
- Fixed: cache cleanup preserves split timing history and the groups needed for survivor comparisons when newer runs displace them. (progon-155)
- Fixed: the automatic run-cache cleanup checks its time budget while reading the inventory and removing files. (progon-154)
- Fixed: `progon stats --since` accepts dates before 1970 and durations with leading zeroes, and reports unrepresentable durations as usage errors. (progon-149)
- Fixed: malformed stats replies are rejected per VM so healthy VMs still appear in the pool output. (progon-148)
- Fixed: mutmut memory advice uses the baseline's isolation when the memory journal attributes the kills to that stage. (progon-144)
- Fixed: named mutmut runs contribute to split estimates only when the runner confirms the source files used for the weight. (progon-143)
- Fixed: StrykerJS split runs preserve ordered exclusions, and Stryker.NET estimates apply native glob spans to each matching source file. (progon-142)
- Fixed: Stryker.NET and StrykerJS estimates count overlapping target lines once per run or part. (progon-141)
- Fixed: `--split` starts with fresh estimate history for named gomutants packages with `--since` and named mutmut patterns with configured source paths or file filters. (progon-140)
- Fixed: `progon stats` and `progon top` keep the exact percentile rank when pooling very large sample counts. (progon-454)
- Fixed: `progon top` keeps the week visible when its pooled CPU-hours or capacity are out of range. (progon-455)
- Fixed: `progon stats` shows unavailable pooled caller CPU-hours while keeping the caller's counts and per-VM usage. (progon-456)
- Fixed: `progon stats` displays shares for very large counters and marks an out-of-range percentage as unavailable. (progon-457)
- Fixed: `progon stats` preserves healthy usage rows when a pooled row with mixed integer and decimal contributions overflows. (progon-458)
- Fixed: shell substitutions that BuildKit leaves to the shell no longer cause false Dockerfile heredoc errors. (progon-503)
- Fixed: the client checks whether an image stage is still live after losing the reply to a long folder upload. (progon-502)
- Fixed: the run cache removes image folder archives and build logs at the raw retention deadline, and `show --build-log` marks missing saved logs. (progon-251)

### 0.33.6 - 2026-12-25

- Fixed: image folder limits count identical content only once, even when it is used under multiple names. (progon-189)
- Fixed: project image preparation skips folders referenced only by Dockerfile stages that cannot be reached. (progon-200)
- Fixed: build logs that could only be partly saved to the local disk are marked incomplete. (progon-202)
- Fixed: the client observes the image-stage deadline during folder uploads and reports the VM's stage outcome when a transfer outlasts it. (progon-203)
- Fixed: `progon status` shows the image stage before the first request and while collecting logs, including when a cached image is ready on the first poll. (progon-204)
- Fixed: the summary labels missing or unrecognized image build results as `unknown`. (progon-207)
- Fixed: long image folder uploads keep the client session alive, and lost begin and context replies are retried within the session. (progon-209)
- Fixed: the client rejects late SSH replies and keeps image-stage polls after cancellation within their shared deadline. (progon-211)
- Fixed: cancellation preserves completed and partial build logs when the client resumes log collection. (progon-212)
- Fixed: quoted shell text containing `<<` is read as literal text by the Dockerfile parser, and real heredocs keep their full delimiters. (progon-193)
- Fixed: `progon check` accepts image references split by Dockerfile line continuations. Building these Dockerfiles also requires server support. (progon-179)
- Fixed: Dockerfile `COPY` and `ADD` honor the end-of-flags marker, reject non-string JSON arguments and count inherited heredoc arguments from the header. (progon-185)

### 0.33.5 - 2026-12-25

- Fixed: a failed Cosmic Ray baseline leaves previously saved incremental state in place without an export warning. (progon-483)
- Fixed: a VM probe cut short by the quota deadline no longer extends the host's backoff. (progon-489)
- Fixed: the client stops a mutation run after a kernel OOM kill during recognized startup and reports the phase and memory limit. (progon-494)

### 0.33.4 - 2026-12-24

- Documented that the runner image needs trusted CA certificates for registry access with BuildKit. (progon-245)
- Fixed: image-stage reports and `progon show --infra` retain the registry's reason for a failed image lookup. (progon-246)
- Fixed: `progon check` rejects Dockerfile `RUN --network` and `--security` flags without `=value`. (progon-249)
- Fixed: progress and `progon status` name an image folder as it is being uploaded. (progon-250)
- Fixed: gomutants baseline reruns with Go test JSON output report failed tests with their package and location. (progon-255)
- Fixed: Cosmic Ray saves its session and fingerprints together so overlapping runs cannot mix them. Previously kept sessions are rebuilt on the first run after upgrading. (progon-276)
- Fixed: the last split part retries its notification after a full disk and can notify when an unstarted part becomes abandoned. (progon-461)
- Fixed: an untracked nested Git checkout no longer marks the outer source as having uncommitted changes. (progon-462)
- Fixed: equivalent source destinations work with diff selection and stale accepted-mutant entries. (progon-464)
- Fixed: linked acceptance rows after a pair wait for confirmed cleanup of both predecessor grants. (progon-466)
- Fixed: VM probes respect the remaining quota wait and refusals include provisional disk shortages even when the deadline prevents an acquire. (progon-469)
- Fixed: VM replies can be used while another client holds their local reachability record lock. (progon-479)

### 0.33.3 - 2026-12-24

- Fixed: image-stage VM fallback keeps current disk shortages and their measurements from status checks or acquisition, and can use a VM that recovered during the quota wait. (progon-221)
- The acceptance harness counts runs against `--parallel` and reserves two places for an overlapping pair, so pair rows require a limit of at least two. (progon-241)
- Linked acceptance rows start only after their predecessor reports that its grant was released or expired. (progon-242)
- Fixed: VM choice waits for outstanding probes before acquiring on a VM that only has provisional disk room. (progon-426)

### 0.33.2 - 2026-12-24

- Fixed: `progon wait` reports an abandoned background launch or split part as an infrastructure failure, even if a full disk prevented recording the launch failure. (progon-274)
- Fixed: a failed mutation console write no longer breaks the mutation tool's output pipe, and the runner logs that the console is incomplete. (progon-273)
- Fixed: when mutation results cannot be collected, progon can report the last saved live counter if the results archive yielded no readable counter. (progon-272)
- Fixed: a failed group summary write leaves the notification available to another finishing process. (progon-275)
- Fixed: snapshot paths agree with planning paths for equivalent source destinations, and conflicting source entries are named in the error. (progon-277)
- Fixed: malformed cached supervisor PIDs and missing split-part report metadata no longer break run commands. (progon-278)
- Fixed: excluded paths and submodule changes outside the snapshot no longer add the uncommitted-changes mark. (progon-280)
- Fixed: forcing pytest colour no longer turns an empty selection into an infrastructure failure. (progon-403)
- Fixed: periodic mutmut location diagnostics use the runner's bounded loop log. (progon-404)
- Fixed: cancellation during a full-disk retry no longer interrupts publication of an already completed run. (progon-437)
- Fixed: the client frees the source snapshot before writing the final report, leaving more room for the report and its summary. (progon-438)
- Fixed: accepting from an outer workspace now points to the intact nested checkout that owns the existing run's registry. (progon-439)
- Fixed: a disappearing entry during local snapshot validation is reported as a snapshot failure before any upload. (progon-441)

### 0.33.1 - 2026-12-24

- Fixed: `progon top` keeps healthy VMs' weekly data when a VM sends an out-of-range exact CPU contribution. (progon-435)
- Fixed: `progon stats` keeps healthy data when a VM sends invalid CPU-hour or GiB-hour measurements. (progon-445)
- Fixed: `progon top` keeps rendering healthy VM data when a VM sends out-of-range load or wait measurements. (progon-446)
- Fixed: TOP 7 DAYS keeps ranking the other projects when a pooled CPU-hour total is too large to display. (progon-447)
- Fixed: `progon stats` keeps other usage rows when a pooled CPU-hour or GiB-hour total is too large to display. (progon-448)
- Fixed: the client retries an unanswered source publication check once if time allows, avoiding a redundant archive upload when the tree was already published. (progon-286)

### 0.33.0 - 2026-12-22

#### Upgrade notes

- A gomutants profile whose `args` set `--baseline`, `--baseline-update` or `--baseline-force` is now refused: remove those flags and record known survivors with `progon accept` (client/docs/profiles.md) (progon-361)

- Fixed: live status keeps a gomutants baseline failure visible while gomutants prints the failed tests, so their package summaries no longer look like a coverage run. (progon-360)
- Fixed: gomutants' ratchet configuration no longer changes a progon run's result or fails it before testing. progon disables the tool's configured ratchet on versions that support it and rejects explicit ratchet flags in the profile. (progon-361)
- Fixed: gomutants cache recovery matches a multiline edit whose first line contains a literal arrow, preserving its measured result and avoiding a spurious pending mutant. (progon-362)
- Fixed: progon can list the tests a gomutants baseline failed even when the runner could not write the baseline status file. (progon-363)
- Fixed: a failed gomutants baseline test whose package summary was omitted from the log is no longer attributed to the next package. (progon-364)
- Fixed: gomutants can recover outcomes from the kept cache without a channel marker or with a malformed tool report, and diagnostics for a truncated cache identify the gomutants version. (progon-365)
- Fixed: the client retries final report, summary and state writes on a full disk after releasing the grant. If it still cannot finish, it reports the disk error and keeps the raw results. (progon-348)
- Fixed: a snapshot file that disappears or shrinks during packing is reported as a local snapshot failure and the grant is released without uploading the archive. (progon-353)
- Fixed: short VM leases can still retry collecting results after the client's disk fills up. The final fetch error and the earlier wait for space are both reported. (progon-351)
- Fixed: later mutation outcomes still match the registry when a temporary profile was replaced by a symlink or an older client cleaned up a run made with it. (progon-350)
- Fixed: `progon accept` refuses a temporary profile's recorded registry after its repository disappears, and profile validation rejects equivalent source destinations such as `.` and `./`. (progon-349)

### 0.32.2 - 2026-12-22

- Fixed: `progon top` ranks the week’s projects before rounding their pooled CPU-hours, breaking exact ties by name when servers provide exact contributions. (progon-324)

### 0.32.1 - 2026-12-22

- Fixed: a VM short only of disk, whose server says that room is an estimate (its build cache may free more), is asked after the VMs that have room, instead of being passed over until its `gc` ages the cache out. (progon-371)
- Fixed: `progon top`, including watch mode, keeps showing healthy VMs when another VM sends a malformed grant. (progon-334)
- Fixed: failure to start a quota-wait withdrawal leaves that announcement to expire without changing the run's result or preventing grant release. (progon-333)
- Fixed: repository names recognize single-letter SSH aliases in `user@host:path` origins and use the checkout name for local drive paths such as `C://work/app.git`. (progon-313)
- Fixed: origins with too many nested Git remote helpers fall back to the checkout name instead of stopping run preparation. (progon-315)
- Fixed: the repository name preserves trailing spaces in the checkout directory when the origin cannot be used. (progon-314)
- Fixed: `progon stats` skips a VM's malformed repository verdict or usage breakdown while retaining valid data from the pool. (progon-316)
- Fixed: `progon top` refreshes each VM's WEEK data from the cycle start and shows its age since that VM's reply arrived. (progon-335)
- Fixed: TOP 7 DAYS breaks equal CPU-hour totals by project name, including at the five-project cutoff. (progon-336)

### 0.32.0 - 2026-12-22

- Fixed: the live progress of a jest run names a test file whose path has a space by its whole path, as the run's report does, instead of cutting it at the first space; the time jest writes after a slow file and the memory of `--logHeapUsage` stay out of it (progon-381)
- Fixed: the live progress of a pytest run with forced colour (`--color=yes` in `args`) counts its tests, with pytest-xdist too, instead of none (progon-382)
- Fixed: the live progress of a pytest run no longer takes a test whose parameter id holds ` ... skipped`, ` ... ok` or another end of a unittest line for a unittest result in a suite `tests`; each `mode` of the python adapter reads only its own runner's lines (progon-383)
- Fixed: the live progress of a pytest run counts a test whose teardown skips or errs as the run's report does, once and by its final outcome, also with pytest-xdist's `--dist each` (progon-384)
- Fixed: the live progress of a pytest run reads the right status and name where a `]` stands before another status word: in a parameter, in a skip reason that `-vv` wraps, and in the path of an inherited test's file (progon-385)
- Fixed: the summary and `progon status` give the connections the mapped-port relay refused, `broker refused 340 relay connection(s) in 3 relay_busy event(s)`, instead of counting each burst as one request; `report.json` has them in `broker.relay` (progon-392)
- Added: the errors of the runner's background loops (activity line, memory journal, live mutants, Stryker.NET's live channel) are kept in the run's `results/progon/loop-<name>.log`, at most about 64 KiB each, instead of being dropped (progon-398)
- Fixed: a short step no longer leaves, now and then, its activity watcher running for the rest of the run, writing `<stage>: <line>` of a stage that had ended over the current one (progon-340)

### 0.31.1 - 2026-12-21

- Fixed: a Stryker.NET run no longer ends up to 5 s late: its log monitor and its live channel each left a running `sleep` holding the runner's output open after the runner ended; both now run with their output nowhere, as the runner's other background loops do. (progon-395)

### 0.31.0 - 2026-12-21

- Fixed: the live progress of a pytest run reads a test whose parameter id holds spaces, `::` (an IPv6 address), brackets, a literal `\n` or a status word with its status and its whole name: the status is the word that ends pytest's line (before a skip's or xfail's reason and the progress, in each `console_output_style`, and before a reason `-vv` wraps), the name all between the first `::` and it; such a test no longer shows as `FAIL <file> <name cut at the first space>` with the live `failed` counter grown, or goes uncounted; and the lines of pytest's sections after the tests (failures, the short test summary) are no longer counted as tests (progon-366)
- Fixed: the live progress of a pytest run counts an xfail as skipped and a (non-strict) xpass as passed, as the run's report does, instead of an xfail as passed and an xpass as a failure shown with `FAIL` (progon-366)
- The live progress of a pytest run also reads pytest-xdist's output (`-n` in `args`: `[gwN] [ NN%] PASSED <test id>`), whose tests it counted none of before (progon-366)
- Fixed: the live progress of a pytest run counts a test that passes and then fails in its fixture's teardown once, as the failure the run's report has, instead of a pass and a failure; leaves ` <- <file>` (`-vv`, a test defined in another file) out of a failure's name; and keeps counting after a `==== ... ====` line of a plugin's own, ending the count only at pytest's sections after the tests (progon-366)

### 0.30.0 - 2026-12-21

- Added: `progon top` closes a VM's LOAD line with `disk refused <age> ago: <code> on <filesystem>` while its last refusal for disk (`status.disk_refusal` of a server that gives it) is younger than a day, and its `--json` document gives it as `vms[].disk_refusal`. (progon-355)

### 0.29.1 - 2026-12-19

- Fixed: gomutants v0.8.0 (its latest release, which progon installs by default) and any later release keep a run's results on the way again: progon reads gomutants' cache by its format (the fields it reads, with their types, and statuses it knows), not by a list of versions, so a new release no longer turns the cache off until a client knows it; a cache of another format is not read (also in a run that died before the runner recorded its decision), with one line that names the version and what does not fit, and a kept one is not reused; the note before a run whose `options.version` pins a version is gone (progon-356)
- Changed: a failed gomutants baseline under v0.8.0 or later names its failed tests from the go test output gomutants itself prints, and progon no longer runs that go test again; an earlier version, or one whose number progon cannot read, keeps the rerun into `results/gomutants/baseline-rerun.log` (progon-356)
- Fixed: gomutants' console lines of an edit with an empty side (`go → `, `defer → `, a removed select clause, ` → break;`) are tied to their cache entries, so a run that dies no longer counts such a measured mutant once more as a lost result, nor loses a `--baseline` run's counts; a mutant is placed where gomutants reports it (its console, cache and own report, the line `--lines` and `--since` select by), also where v0.8.0's Stryker report starts its span elsewhere (a removed select clause at its `case` or `default`), with the source line of that place, so a kill binds to it, a kept cache drops its entry and a run that dies places it alike; a mutant of that report without a replacement (gomutants leaves an empty one out) is a deletion, `""`, with its fingerprint. The six mutators gomutants v0.8.0 added are read with their names, places and fingerprints (progon-356)

### 0.29.0 - 2026-12-16

- Faster: a run whose sources go through the VM's source store no longer packs the archive of its snapshot before `source-ask`; it only hashes the files for the manifest (0.13 s instead of 0.9–3.2 s for the packing on trees of 10 and 95 MiB) and packs the archive only when it goes up with `upload`; a run that sends the archive at once (a VM without the store, or `PROGON_NO_SOURCE_STORE=1`) makes no manifest at all. (progon-347)
- A run whose source store's way falls back to `upload` after the manifest was made checks the archive against the manifest as it packs it: a snapshot changed meanwhile (a file changed, added or removed under the run's `src/`) fails the snapshot stage instead of sending other sources than the ones the run was asked for. (progon-347)
- Faster: a VM that names `source_publish` gets `source-ask --publish` with the run's runner script after the manifest, so a run whose other contents its store holds all sends its sources in one call instead of `source-ask` and `source-put`; contents it lacks still go with `source-put`, and a VM without the feature gets the two calls as before. The 780 s the store's way may take now count from its first call: a call begins only while the time spent and its own timeout stay within them. (progon-347)

### 0.28.1 - 2026-12-16

- Fixed: a client's disk that is full for a while no longer ends a run on the VM and loses what it measured: while the run goes on, its progress lines and live records are dropped (counted in a warning) instead of ending it with `during the run: no space left ...`; results whose archive or unpacking finds the disk full stay on the VM, and the client keeps the grant and fetches them again once the free space grows (and at least every 5 minutes), until the grant's lease or a cancel, saying so in the progress and in `progon status` (`waiting for room on the client's disk ...`). (progon-343)
- Fixed: `progon accept` of a run made with a temporary profile outside any git working tree (`--profile /tmp/x.toml`) is no longer refused: the run belongs to the repository it snapshotted, so `accept` writes that repository's `.progon/accepted/<project>.json` and its entries match the runs of the repository's own profile and back (`show` hides them in both); a repository that is no working tree any more is refused with the fix named. (progon-344)
- Fixed: during gomutants' coverage run, baseline test run and per-test coverage map, which print nothing until they end (a baseline with `-integration` can take most of an hour), `progon status` and the heartbeat showed the line of the step before (` done (13m2s)`) and then `no progress`: they now name the step (`in gomutants' baseline test run for 25m, which logs no progress`), and `stall_timeout_seconds` does not stop a run in one, as for Stryker.NET's per-test coverage capture. (progon-345)

### 0.28.0 - 2026-12-16

- A run waiting for quota announces its wait from the second round on, with the same `status` of each round, to the VMs whose last `status` named `wait_announce` (owner, project, kind, the hash of the request key, the budget, the seconds waited, a TTL of at most 300 s), asks a VM that refuses the announcement the same `status` without it in that round and announces to it no more, and withdraws the announcement in parallel when the wait ends; the VM chosen, the seconds waited, the outcome and the exit code do not change. (progon-311)
- `progon top [--plain] [--json] [--watch [N]]`: the pool now, for a person at a terminal: each VM's host load (CPU bar, memory, disk as `df` counts it, runs, `OVERLOAD`, `drained`), the runs holding it folded by VM, owner, project, kind and repository, the runs waiting for quota (one line per wait however many VMs hold it), the CPU·h and p95 quota wait of the last 8 UTC days and the top 5 projects of the last 7 days; coloured on a terminal, `--plain`, `--json` (format 1) and `--watch` every N s (at least 5); an older server shows as `server too old for top`, a VM without an answer with its reason; it changes nothing on a VM; exit 0 with any answer, 2 with none, 64 usage; a profile cannot be named `top.toml`. (progon-311)
- `e2e/run.sh --top-root ROOT 'shell exit'` runs one row waiting for quota on a dedicated root that the mode holds in drain on every VM with its own owner: the wait must show in the raw `status` of every VM and as one item of `progon top --json` and `--plain` with its fractional CPU as it is, then, the drain lifted and the run granted, be withdrawn on every VM and gone from the next `progon top`; the drain is lifted in every case, never forced, and one not confirmed exits 2 with the procedure to lift it by hand (e2e/README.md) (progon-311)
- The acceptance set has a `source-store-many` project: 600 small files new each set (`[workspace] unique_files`) sent through `source-put` on the source store's root, then the same tree warm: the way and the counts of a put of hundreds of files (e2e/README.md); its time against the archive is a check by hand (client/docs/verification.md). (progon-321)

### 0.27.0 - 2026-12-15

- A run's grant names the repository its sources come from: the URL git fetches the remote `origin` of the project's repository from, without its userinfo (user, password, token), query or fragment, also inside `<transport>::<address>`, else (a local origin, one whose host cannot be told for sure, or none) the name of its top-level directory, never a path; it goes with `acquire --repository` only to a VM whose `status` names `repository` in `features`, so an older server is asked as before. (progon-310)
- `progon stats` names your top repositories after your top projects; `--full` shows your repositories, verdicts, expiries and usage by repository, and the repository of each grant; `--json` has the same (`mine.repositories`, `verdicts_by_repository`, `expired_by_repository`, `usage.by_repository`); a VM that does not report repositories counts as none. (progon-310)
- The configuration guide says how to put the agent and the machine into the run owner with `run.owner` and `run.owner_env`, so the holder of a grant can be told on the VM. (progon-310)

### 0.26.0 - 2026-12-15

- A VM whose operator enables the source store gets a manifest of the sources and then only the contents its store lacks, instead of the whole archive: `source-ask`, then `source-put`; without the store, with `PROGON_NO_SOURCE_STORE=1`, or after a failure of that way that `upload` survives, the archive goes up with `upload` on the same grant as before, and the run's `state.json` records the way as `upload`. (progon-284)
- `progon show <run>` of a run or a part ends with one line of the way its sources went up, `upload: source store, <N> files, <k> sent (<size>)`, `upload: archive (<reason>[ <code>])` or `upload: unknown`, and its `--json` has the key `upload`; `report.json`, the summary, `status`, `wait` and the other forms of `show` do not change. (progon-284)

### 0.25.2 - 2026-12-14

- Fixed: the live counter of a mutmut run no longer stands still for hours while mutmut measures: its output went through `tr '\r' '\n'`, which holds what it writes to a pipe in a buffer, and with one worker mutmut redraws its counter once per mutant, too seldom to fill it, so `progon status` kept the last phase it had seen with "no progress"; the carriage returns are now turned into newlines by a filter that passes each line on at once (progon-285)

### 0.25.1 - 2026-12-12

0.25.0 was tagged but never published: a test failed in its release run (the fix below). 0.25.1 ships everything listed under 0.25.0. (progon-271)

- Fixed: the test of the survivor preview of the mutation progress filters no longer depends on whether awk counts bytes or characters: on a machine whose awk counts characters (a CI runner) the wide change it cuts was shorter than the preview and the test failed (progon-271)

### 0.25.0 - 2026-12-12

#### Upgrade notes

- A Stryker.NET profile whose `options.command` is not `dotnet stryker` (e.g. `sh -ec 'cd tests/X && exec dotnet stryker "$@"'`), with no `--config-file` in `options.args`, is refused before the run when a config in `workdir` competes with another config of the snapshot (the one Stryker.NET reads in its directory: the first of `stryker-config.json`, `.yml`, `.yaml`; a symlink to a file the snapshot takes included), or, with no config in `workdir`, when one anywhere in the snapshot sets a `since` or `baseline` progon has to turn off for that run: name the one Stryker.NET reads in `options.args` as `["--config-file", "<path relative to workdir>"]` (progon-270)

- Added: the summary, `progon show <run>` and `progon status <run>` (a running run too, and a run an earlier client finished) name what was tested in one line under the first, `source: <commit> + uncommitted changes`: the commit of each source's repository (12 hex digits) when the run started, before it asked for a grant, and whether its directory had changes; several sources are named by their `dest`, each with its own mark (`source: . 0123456789ab + uncommitted changes, lib 89abcdef0123`); a split's group says it once when every part names the same commits with the same marks, else per part (progon-267)
- Fixed: a Stryker.NET run whose `options.command` changes directory before Stryker.NET reads `stryker-config.json` no longer runs with that config's own `since` (which stopped it with "Could not locate git repository" and no mutant measured): progon refuses it before the run and names the config to give as `--config-file` in `options.args`; that path is relative to `workdir`, and Stryker.NET now always gets it (or progon's copy of it) by absolute path, as it does a config in `workdir` when `options.command` is not `dotnet stryker`, so a command that changes directory reads the same file (progon-270)
- Fixed: a gomutants, StrykerJS or mutmut run whose disk fills up keeps the live counter it had: the counter (`progon/mutants.tsv`) was rewritten in place, and a write that failed on a full disk left it empty, so such a run kept no data at all; it is now written aside, read back and moved in; after an append to `progon/survivors.tsv` that failed half-way the file is rewritten from its whole rows, so that survivor no longer joins the next one, and a copy that failed is removed; a survivor's change is cut to at most 1000 bytes there, never inside a character (the console keeps it whole) (progon-271)
- Added: a gomutants run that measured a mutant quotes the console's `no space left on device` error line, never a line of a mutant's own change (one that full disk stops before any mutant measured, reused or recovered from the run's own cache stays the tool's failure, a cache kept from an earlier run and an INFRA ERROR included), in the reason when gomutants' reports are missing, else as a note; a profile whose `options.version` pins a gomutants version whose cache progon does not read gets a note before the run that a run ending before gomutants' reports keeps only its counter (progon-271)
- Fixed: the free-space check before a run asked for each snapshot's limit (`snapshot.max_mib`, 256 MiB by default) and 1 GiB, before the snapshot existed, so a small run was refused on a disk with room for it; it is now made once the snapshot is (every part of a split together), on the filesystem of the runs, and asks, estimated, the larger of the snapshot's archive as measured on disk and twice the results the last finished run of the project and kind recorded (else 256 MiB; a split: that for each part, its archives together), and 64 MiB; both archives are made in the run's directory; the cleanup it makes stops after about 30 s; the refusal names the estimate, its parts and the largest runs of the cache; a disk that fills later is one line naming where and what is free, not a traceback (client/docs/configuration.md, "Free space") (progon-264)

### 0.24.0 - 2026-12-12

#### Upgrade notes

- A Stryker.NET run whose test projects mix xUnit v3 with other test frameworks is now refused before the run: put the xUnit v3 test projects into a kind of their own; a run on xUnit v3 test projects needs dotnet-stryker 4.13.0 or later, an older one stops before Stryker.NET starts, naming the version to install (progon-266)

- Changed: `e2e/run.sh` prints a line as it starts, a progress line every 10 minutes (rows done, mismatches so far; a row is compared once its run has finished, beside its step's `progon wait`, a pair row once its step has ended), then only the rows that do not match and `N of M row(s) match` (a pair's two runs and `--also-root`'s two roots are one row; the VMs no row ran on counted with it), a mismatched run with its VM and host; the whole table, each run with its row and the results as JUnit XML go to `e2e/.work/` (`table.txt`, `runs.txt`, `junit.xml` beside `wait.log`), where it used to print a line for every row and every run id (e2e/README.md) (progon-265)
- Fixed: a Stryker.NET run whose test projects are all on xUnit v3 gets Stryker.NET's MTP test runner (`--test-runner mtp`, unless `options.args`, `options.command` or the Stryker.NET config sets a runner): on VSTest such a project runs outside the test host, its coverage capture failed and every mutant ran against the whole suite until the run's timeout; the run's test projects are those Stryker.NET 5.2.0 takes, in solution or target-project mode, by its own test-project rule over what every build has (no Condition, through Directory.Build files, imports and project SDKs); a mix of xUnit v3 and other test projects is refused before the run, naming both, and dotnet-stryker older than 4.13.0 (no `--test-runner`) is refused with its own line in the summary (progon-266)
- Added: a Stryker.NET run whose coverage capture failed says so in the summary, and with no mutant killed that its survivors may be false; Stryker.NET's per-test coverage capture (the MTP runner runs each test alone, logging nothing) is named in `progon status`, the heartbeat and a timeout's reason (`stopped during Stryker.NET's per-test coverage capture of N tests; give the run a larger --timeout or narrow it`) instead of `no progress`, and `stall_timeout_seconds` does not stop a run in it (adapters: `quiet_phase`) (progon-266)
- Fixed: the mutants of a Stryker.NET run stopped at its timeout that had no result yet are `not reached`, not `result lost`: the stop's TERM to the live channel's curl was taken for a break of the channel; such a run says that some of them may have been under test, or had a result on its way, at the stop (progon-266)

### 0.23.2 - 2026-12-11

- Fixed: a Python unittest run (`unittest-discover` and the other unittest modes) whose tests start a multiprocessing child with the `spawn` or `forkserver` start method runs that child's target: progon's unittest runner ran the tests when it was imported, and such a child imports the main module again, so each child ran the selected tests again, its target never ran and the report merged the output into one test with an unsure status (progon-263)

### 0.23.1 - 2026-12-10

- Fixed: a gomutants run whose baseline (its second run of the tests, after the coverage run) fails is `FAILED`, a failed test `baseline test run` of the initial run, with `mutation: not run`, and names the tests that failed: gomutants discards that run's output, so the runner runs the same go test again into `results/gomutants/baseline-rerun.log` (skipped, with the reason, under `--integration`, `--config` or a `.gomutants.yml` that sets tags, test flags or `integration`); it was an infrastructure failure with only `baseline test failed: exit status 1` (progon-247)
- Fixed: gomutants stopped by an error of its own before its first mutant gives the same verdict whatever its version, an infrastructure failure with the tail of its console; with a version whose cache progon does not read it was `NOT GREEN (no mutant measured)`, which named the cache and not the error (progon-247)

### 0.23.0 - 2026-12-10

- Added: profile keys `image_build` (a folder of `.progon/images/` whose Dockerfile builds the runner image) and `image_build_timeout_seconds` (60..86400, default 5400); a kind's own `image` or `image_build` replaces the other from `[defaults]`, both in one table conflict, an inherited time limit goes with its `image_build`, and `image_setup` or `prepare_image = false` with `image_build` is refused naming the table it came from (progon-164)
- Added: the folder of an `image_build` is taken from `.progon/images/<name>/` beside the profile (whatever `root` and `[[source]]` say), in a git working tree, with the files a snapshot would take; symlinks, devices, setuid/setgid files, a missing `Dockerfile` and the content limits (128 MiB sent, 512 MiB, 10000 entries) are refused with their rule and path; each file is read once into a normalized gzip tar (times and owners 0) and the canonical `tree` of protocol §5; `.progon/images/` is in no snapshot of the sources nor `--since` diff (progon-164)
- Added: a kind with `image_build` goes only to a VM whose `status` says it can build project images, and asks it with `acquire --image-build`; an older progon-server, a builder not set up and a passing reason are each VM's reason of a refusal `image_builder_unavailable` before any grant, a passing reason keeps a quota wait going, and a refusal of the acquire itself moves on to the next VM; kinds without `image_build` choose among all VMs as before (progon-164)
- Added: the summary has a line per image folder of the stage (`image <folder>: built <key12> in <N>s`, `present <key12>`, `waited <key12> <N>s`, `, registry not checked`), and for a failed build the folder, the step, at most 20 lines of its output and the folders whose log did not arrive; `report.json` gets `meta.image_build` (each image's folder, key, result and seconds, the stage's seconds, its error, the logs read and `log_incomplete`); a group shows the lines once when every part has the same, else per part; `progon show <run|group> --build-log` prints each folder's build log or why there is none (progon-164)
- Added: a kind with `image_build` builds its image as stage `image` of the run on the grant's VM, before the sources go up (`image-build --begin`, only the folders the VM lacks, polls of 25 s), and starts the tests from the final image's id with their own `timeout_seconds`; `progon status` says `building image <folder> (step <i>/<n>, <elapsed>)`, `waiting for image <folder>: …`, `freeing disk for image <folder> (…)` or `image <folder>: present`; every folder's whole log is read into `image/<folder>.log` before the release; a failed stage uploads and starts nothing (progon-164)
- Added: an image stage that fails for a resource of its VM (`image_builder_unavailable` after the grant, `image_insufficient_disk` after eviction, `image_disk_full`) releases the grant, leaves that VM out and acquires on the rest of the pool in the same call; a failure of the description or a closed grant is never tried elsewhere; with no VM left the run fails at stage `image` naming every VM it was tried on with the free, needed and evictable MiB each gave (progon-164)
- Changed: Ctrl-C or `progon cancel` anywhere in the image stage (its begin, a folder sent, a poll, a log read) cancels the stage on the VM once, reads its outcome and logs to their end, then releases the grant, and nothing is packed, uploaded or started (an interrupt during the log reads was lost before, and the run went on); a poll without an answer is tried again every 5 s and given up 50 s after the last answer, no call outlasting that; a timeout's summary line says whether the build or the wait for another run's build ran out (progon-164)
- Added: the runner of a kind with `image_build` looks for the utilities it runs in the image's PATH before anything else (`mkdir`, `date`, `cut`, `mv`, `rm`, `cat`, `tail`, `wc`, `sleep`, `kill`; `git` for `--since`; `git` or `patch` for a baseline; and what the run's options add): a lack fails the run at its start, stage `image`, `image_tools_missing`, naming each one and what needs it, with the hint on such an image, which a server's `image_unusable` gets too; kinds without `image_build` get the runner as before (progon-164)
- Added: in a kind with `image_build` and `broker = true` the broker's tools stay first in PATH at every step: a PATH from the kind's `env` or from a prepare step's `$PROGON_ENV` follows them, so the tests find a tool such a directory holds and `docker` is still the broker's; kinds without `image_build` keep the PATH they set (progon-164)
- Added: `progon check` and the start of every run refuse an `image_build` description before any VM, exit 64, with `image_build_invalid`, the rule, the place and a hint: a missing folder or `Dockerfile`, a folder outside git, a `progon.local/<name>` to a missing folder, with a tag or through a variable, a chain that cycles or is deeper than 8 folders, a Dockerfile the parser refuses (the client's copy of the server's, held to it by one corpus), a literal `--platform` other than `linux/amd64`, the content limits summed over the chain (a shared folder counted once); the folders are read once and kept in the run's or the group's directory for the run, the background run and every part; `check` names the image as `image_build <name>: <n> folders, tree ...` (progon-164)
- Added: the acceptance set has an `image-build` project, a chain of two image folders whose Dockerfiles use a cache mount, heredocs, `COPY --chmod`, `COPY --from` by index, stage and external image, a mount of an external image and an ONBUILD trigger; e2e expectations get `[workspace] nonce` (the row runs its profile in a tree of its own with a new file in that image folder, so its key is one no VM has), `same_vm_as` (a row run after another, alone on its VM) and rows refused at stage `image` (e2e/README.md) (progon-164)
- Added: `e2e/run.sh --also-root ROOT2 'project kind [args]'` runs one row whose image key is new from two roots of one VM: the second starts on the first's VM once the first's live state shows it building its image, and the pair must show that folder `built` once and `waited` once with one image id per folder; a first run never seen building is a mismatch and the second root does not start (e2e/README.md) (progon-164)
- Added: e2e rows run in sequences of any length on one VM (`same_vm_as` may name a row that follows another; each step starts once the step before it has ended) with `[[row.edit]]` (files of the scenario tree written and committed before the step), `images` (each folder's `built`, `present`, `waited` or `absent`) and `same_image_ids` (the image ids of the run it follows); `pair = true` runs a row's builder and, once it is seen building, its waiter from one root on one VM; `build_log` checks `progon show <run> --build-log`; `[workspace] modes` gives files of the tree an access mode before the commit (e2e/README.md) (progon-164)

#### Upgrade notes

- A profile with `image_build` needs this client (an older one refuses the unknown key) and VMs whose progon-server builds project images (`image_build` in `status`); kinds without it run on every VM as before (progon-164)

### 0.22.3 - 2026-12-10

- Fixed: a gomutants v0.7.5 run (its latest release, which progon installs by default) again keeps its results on the way in a cache progon reads, so a run that dies keeps the mutants measured so far; it ran with `--cache=off` and a run that ended before gomutants' reports kept none (progon-247)

### 0.22.2 - 2026-12-09

- Fixed: the client's test suite no longer fails when a run's lines cross a second between the two runs a test compares (the outcome delivery tests compared wall-clock times). The client itself is the same as 0.22.1, which was tagged but not released because its CI failed on this (progon-136)

### 0.22.1 - 2026-12-09

- Fixed: a progon running from a pyz (`progon wait`, a background run's supervisor, any long command) no longer fails with `ZipImportError`, a zlib error or `SyntaxError`, or loads code of another build, when `progon update` or another command's auto-update replaces progon.pyz while it runs: a pyz now reads its archive once at its start and runs its modules and files from that copy, and a background run gets the copy of the command that started it; a process started from an older pyz is still exposed until it ends (progon-170)

### 0.22.0 - 2026-12-08

- Fixed: the client's run cache (`~/.cache/progon/runs`, `groups`) no longer grows without limit and fills the disk: the raw results of a run (`results/`, `server/`, `run.json`, a source snapshot left behind) are removed once it ended more than `run.keep_results_days` ago (`PROGON_KEEP_RESULTS_DAYS`, default 2), and a whole run, or a split run's group with its parts, once it ended more than `run.keep_days` ago (`PROGON_KEEP_DAYS`, default 14), keeping the 5 newest of each project and kind and never touching a run still going; what the history marks of accepted mutants (`killed <run>`, `history unverifiable`) read of a run or group is kept in `<home>/evidence/<project>/<kind>.json` before it is removed whole, so a mark stays when its run goes; a run makes that pass before it starts, at most once an hour, within about 10 s, and says on stderr what it removed; the new command `progon clean [--dry-run] [--days N]` makes it at once; a run whose disk has less free space than its snapshots and 1 GiB is refused with exit 2 (stage `snapshot`) after a pass, before a grant is requested, instead of failing with ENOSPC while it prepares (progon-151)
- Fixed: `progon show` marks a stage's log or a test's attachment that is no longer in the run directory with `(not on disk)` (`--failed`, `--infra`, `<test>`, the same of a group, and the `log=` of a summary built again for `show`, `status` and `wait`), instead of naming it as if it could be opened: a green run without `--keep` drops its raw results (progon-151)
- Changed: `clean` is now a command: a profile named `clean.toml` cannot be run (`progon check clean <kind>` says to rename it) and `progon clean <kind>` is the command's usage error with that reminder; rename such a profile before updating (progon-151)

#### Upgrade notes

- `clean` is now a command: rename a profile named `.progon/clean.toml` before updating the client (progon-151)

### 0.21.0 - 2026-12-08

- Added: `progon stats [--full] [--json] [--since P]` asks every VM at once (each within 15 s, with this machine's base) what the pool did in a window (`<N>h`, `<N>d`, `<N>w` or `YYYY-MM-DD`, default `7d`): at most 6 lines of runs and each VM's share, waits, verdict shares and yours, with the marks of VMs that gave no answer; `--full` and `--json` add the aggregates by project, kind and base and the grants; exit 0 with any VM's answer, 2 with none, 64 for a wrong argument (progon-136)
- Changed: `stats` is now a command: a profile named `stats.toml` cannot be run (`progon check stats <kind>` and `--profile stats.toml` say to rename it) and `progon stats <kind>` is the command's usage error with that reminder; rename such a profile before updating (progon-136)
- Added: after the summary a run tells its VM how it ended (`report`: the verdict label, test counters, the seconds it waited for quota and the owner's base) when the VM takes it, in the background within 10 s (the call gets at most 9.5 s from the summary's last line); output, exit code and the moment of the summary do not change, a failure goes only to `server/calls.log`; a run prepared before this client sends nothing (client/docs/configuration.md) (progon-136)
- Changed: an empty `run.owner` in the config file counts as unset (`<user>@<hostname>`) instead of refusing to load; another type is still refused (client/docs/configuration.md) (progon-136)

#### Upgrade notes

- `stats` is now a command: rename a profile named `.progon/stats.toml` before updating the client (progon-136)
- `progon stats` needs progon-server 0.12.0 on a VM; a VM with an older server is named as too old for stats and the other VMs still answer (progon-136)

### 0.20.3 - 2026-12-07

- Fixed: the `--split` estimate of a run of named targets of gomutants, Stryker.NET and StrykerJS weighs each target by the source lines of what it takes, not 1 per target, so one large target's speed no longer multiplies every later run by its number of targets: a gomutants package pattern the lines of the non-test `.go` files of its packages (with `--since`, their changed lines, which no longer mix 1 per pattern into the `since` history), a Stryker.NET glob those of the product's `.cs`/`.fs` files it takes (not obj/, bin/, the test projects, the `!` exclusions) and a `{a..b}` span the lines it overlaps, a StrykerJS pattern those of the source files under workdir it takes less the `!` exclusions and `file:first-last` its lines; a run weighs each package or file once; a target whose weight cannot be counted (a gomutants import path, a glob taking no such file) counts as 1 and keeps its run out of the history; such runs have the basis `package-lines` (gomutants) or `file-lines` (Stryker.NET, StrykerJS), and earlier ones recorded as `explicit` are not used for them (progon-133)
- Fixed: the `--split` weight of a mutmut name pattern counts only the functions of the files mutmut mutates, as its config in workdir has it (`source_paths`, else `paths_to_mutate`, else mutmut's guess of `lib`, `src` or the run directory's name, less what `only_mutate` and `do_not_mutate` keep out), so two patterns that select the same mutants weigh the same; when the files cannot be told from the snapshot (a config mutmut would fail on, a source path outside workdir, none to guess) a pattern's weight is not known (counted as 1, the run kept out of the estimate's history) (progon-134)
- Fixed: the mutmut advice for a run killed for memory follows the process isolation the run's mutmut used, which the runner asks mutmut's own config for after `prepare` and before `mutmut run`, not the config in the snapshot: a `prepare` that writes `process_isolation = "forkserver"` no longer gets the advice to set it, nor one that turns it back to `fork` the advice that it is set already; when it is not known (a `wrapper`, the launcher's interpreter not found, a config mutmut could not read) the advice says it holds if mutmut ran with its default `fork` (progon-135)

### 0.20.2 - 2026-12-07

- Fixed: the `--split` estimate of a mutmut run of named targets weighs each name pattern by the source lines of the functions and methods whose mutants it takes, not 1 per pattern, so one large pattern's speed no longer multiplies every later run by its number of patterns; a run weighs each function its patterns take once, `--split auto` counts parts by each pattern's own weight, a pattern of some mutant numbers keeps its run out of the history, a run with incomplete mutation data or a kill no mutant explains gives no speed, and the auto line says the planned parts' estimate; such runs have the basis `function-lines`, and earlier ones recorded as `explicit` are not used for them; a pattern matching mutant numbers (`x_f__mutmut_[2-9]`) weighs its functions, and one whose weight cannot be counted (no function read, a file the client cannot parse, neither `__mutmut_` nor a trailing `*`, a trailing-`*` pattern whose match may depend on the mutant's number) counts as 1 and keeps its run out of the estimate's history (`work.comparable: false`) (progon-127)
- Fixed: a mutation run where the kernel killed a mutant's process for memory is no longer an INFRASTRUCTURE FAILURE when the runner lived: the runner gives the tool's process and every process it starts the highest `oom_score_adj`, so the kernel kills one of them and not the runner, and the client fails no stage for the runner container's OOM mark when it is the only OOM-killed container of the grant (the server's count included), the runner's memory journal ends with its final reading, every kill fell in the test stage, which ended, and while the test stage's tool process ran (new `tool main begin` and `end` readings in the memory journal), the tool's own process exited (an exit code of 128 or less: a wrapper's 137 is the tool's SIGKILL) and the results came whole and complete but for the mutants whose tests died (a `partial` an adapter gives without a reason is read from its mutants; a tool's non-zero exit fails no stage for such a mutant, and a tool a signal ended (its status, or without one the stage's exit above 128) fails its stage whatever its report holds; without the broker a last diagnostics read that failed does not count); such a mutant keeps the tool's result, or is `Pending` (`signal`) where the adapter binds the kill to it, and the kills stay in the summary's memory line; what each tool gives is in profiles.md, "Mutation: a process killed for memory"; the mutmut advice no longer suggests `process_isolation = "forkserver"` to a project whose mutmut config already sets it (progon-130)

### 0.20.1 - 2026-12-07

- Fixed: with `--baseline-without`, a mutmut test stage's `segfault` mutant binds the signal code its own final lookup read with the mutant's file before the baseline ran mutmut again in the same `mutants/` (`located.json`, `code`, from a mutmut version whose `.meta` progon reads), never the code the baseline wrote in the exported `.meta` for the same name and file; without such a code it binds nothing, and a test stage without `mutmut results` takes the counter rather than the baseline's `.meta` (progon-131)

### 0.20.0 - 2026-12-07

- Fixed: a mutmut run stopped before `mutmut results` (its timeout, a cancel) keeps the line, the source line, the replacement, the diff and the fingerprint of every survived, untested or timed-out mutant measured until then: while mutmut runs the runner takes them every 60 s, and once more at the stop, into `located-live.json`, with their exit codes, which keep a survivor whose `.meta` the stop cut or the export left out; one measured after the last take, or whose lookup failed, is said in a note, as before; for a mutmut version whose `.meta` progon reads, without `options.wrapper` (progon-123)
- Changed: the documentation and the tests of `--split auto` say that a run that did not reach its end (TIMEOUT, CANCELLED, INFRASTRUCTURE FAILURE) is never part of the estimate: its seconds are the ceiling or the moment it died (progon-124)
- Added: a run that has made no progress for 5 minutes or more (nothing the runner writes live changed: stage, phase, activity line or the size of its log, counters, failures, mutants) says so in `progon status` (`no progress for 49m`), its heartbeat lines and the reason of a `TIMEOUT`; `stall_timeout_seconds` (default 0, off) stops such a run as a `TIMEOUT` whose stage has `stalled: true`, with what it measured until then (progon-122)
- Fixed: a mutmut mutant name two files give (a `.meta` mutmut copied with the project's tests, or two sources such as `src/calc/core.py` and `calc/core.py`) is one `Pending` mutant with no place or change, in the file its name makes, and the run partial, instead of one record's result, file and diff; a SIGSEGV binds only the record of the mutant's own file; a name outside the run's targets counts for nothing (progon-123)

#### Upgrade notes

- Set `stall_timeout_seconds` in a profile only once every client that runs it is 0.20.0 or later: an earlier client refuses the key as unknown (progon-122)

### 0.19.0 - 2026-12-05

- Changed: a run's grant owner is its base (`run.owner`, else `<user>@<hostname>`) followed by the session identity of the agent that runs it, `<base>/<label>=<value>[,...]` from `CLAUDE_CODE_SESSION_ID` (`claude`), `CODEX_THREAD_ID` (`codex`), `GROK_SESSION_ID` (`grok`), `KIMI_CODE_SESSION_ID` (`kimi`) and the variables `run.owner_env` names, and `<base>/id-<32 hex>` when that readable form is longer than 128 characters (the first 32 hex digits of the SHA-256 of the whole readable form, the base cut at its end so that the owner is 128 characters), so agents that share one config and machine get owners of their own when their accepted session identities differ; a non-empty `PROGON_OWNER` is still the owner as it is, and with no accepted identity variable the owner is the base, as before; the owner is worked out once, when the run is prepared, and the VM choice's `status` and `acquire` carry that one: from its background supervisor, a repeated `acquire`, another VM, a grant taken back, every part of a split run; releasing a debt sends no owner (client/docs/configuration.md) (progon-75)
- Added: `[run] owner_env = ["NAME", ...]` names more variables with a session id (an agent CLI progon does not recognise, a site's own); a name is `[A-Za-z_][A-Za-z0-9_]*`, not a label of the recognised CLIs and not starting with `PROGON_`, else every command that loads the config stops with a configuration error naming the file and the key; an identity value is taken when it is 1 to 64 characters of `[A-Za-z0-9_.:-]`, an empty one is skipped, and any other is left out of the owner with one line per variable and command on stderr, `progon: <NAME> is left out of the run owner: <reason>`, never its value (client/docs/configuration.md) (progon-75)
- Changed: a command that runs tests refuses the owner of the source it takes when it breaks the client's rule (1 to 128 characters, no control character, valid UTF-8, not starting with `-`; stricter than progon-server, which takes `-` and `-1`) before any VM is asked, the auto-update's version check included, exit 64, naming its source (`PROGON_OWNER`, `run.owner in <file>`, `<user>@<hostname>`) and the rule but never the value; commands that send no owner load such a config and work as before (progon-75)
- Added: `progon status <run> --json` (a part's id too) has `owner`, the owner the run was prepared with, kept in its state also after the cleanup of a green run and for a part cancelled before any VM, `null` for a run an earlier client prepared; `progon status <group> --json` has it in each part's row; the text of `status`, `show` (`--json` too) and `list` do not show it (client/README.md) (progon-75)

#### Upgrade notes

- Inside an agent session the grant owner changes: it is the base followed by the session identity, so `progon-server status --owner <base>` no longer lists the new grants of a run whose owner has that suffix (with no accepted identity variable the owner is still the base); set a non-empty `PROGON_OWNER` to keep one fixed owner; grants and run directories made before keep the owner they were made with (progon-75)
- An owner starting with `-` (also `-1` and `-`, which the server accepted), longer than 128 characters, with a control character or not valid UTF-8 is refused by the client before any VM call (progon-75)
- Add `run.owner_env` to a config only after every client that reads it is updated: an earlier client refuses the key as unknown in every command that loads the config, its auto-update included; going back to an earlier client requires removing the key (progon-75)

### 0.18.0 - 2026-12-05

- Added: every stage of the runner, `prepare` steps first, has `PROGON_NARROWING`, the absolute path of a file with the run's narrowing arguments as the adapter took them, one per line (empty without narrowing; a split part has all of the caller's targets, a diff run without targets none), so a prepare script can bring up only the stand the selected tests need; a narrowing argument with a line break, or not valid UTF-8, is now refused (exit 64) by a run and by `progon check`; the runner script is written as UTF-8 whatever the client's locale (client/docs/profiles.md, "Narrowing in prepare steps") (progon-116)
- Fixed: a mutmut run that dies before `mutmut results` reads only the `.meta` of the files mutmut mutates, which the runner records before the run with mutmut's own walk (`mutmut-sources.json`), no longer a `.meta` the project's tests keep and mutmut copied into `mutants/` with them, which made the read not whole or counted disputes; the walk runs as a file outside the project, the `.meta` are taken under the exact `<workdir>/mutants/` the runner records (`mutmut-meta-dir.txt`), and a copied `.meta` skipped or changed while exported leaves M known; without the list (a `wrapper`, a walk that failed, its errors in `mutmut-sources-errors.txt`) every `.meta` under `mutants/` is read, as before, with one line (client/docs/profiles.md) (progon-113)
- Fixed: a run or a split run prepared in the same second as another of the same project and kind, which drew the same id, no longer fails with `FileExistsError`, and a run and a split group no longer share one id (an id names either for `show`, `wait`, `cancel`): making its directory claims the id, the other kind's directory is looked at after it, and a taken one is replaced by another drawn (progon-114)

### 0.17.0 - 2026-12-05

- Added: on a grant network with IPv6 egress (a server with `run_network_ipv6`, which sets `PROGON_NETWORK_IPV6=1` in the run) the jvm adapter appends `-Djava.net.preferIPv6Addresses=true` after the profile's own value (or a prepare step's from `$PROGON_ENV`) to `MAVEN_OPTS` of a Maven build and to `JAVA_TOOL_OPTIONS` of progon's own Gradle command (its forked daemon downloads; `GRADLE_OPTS` does not reach it; the JVM's `Picked up JAVA_TOOL_OPTIONS` note is left out of the summary's log tail and of the last activity a stopped run names), so Maven and Gradle download over IPv6 instead of the host's IPv4 address; the adapter hook `ipv6_options` (client/docs/adapters.md) (progon-69)
- Added: `files = ["artifacts/test-results/*.log", ...]` in a kind names files of the project (globs relative to the workdir: `*`, `?`, `**`) that the run's results get in `results/<adapter>/files/`, also when the runner was stopped (a cancel, the run's timeout, a broker refusal that fails the run): progon-server reads them as declared exports, never through a link, only inside the run's tree, at most 100 000 files and 256 MiB; the summary and `progon show <run>` name them (a file the run left as the snapshot had it is marked), what did not arrive whole and the patterns that matched nothing, `report.json` has `meta.files`, and a green run keeps them while its other results go; a server without declared exports gets none and the summary says so (client/docs/profiles.md) (progon-83)
- Changed: gomutants, mutmut and Cosmic Ray, which progon installs itself, install their latest release by default (were gomutants v0.7.3, mutmut 3.8.1, Cosmic Ray 8.9.0); `options.version` pins one (`"3.10.0"`, gomutants `"v0.7.4"`), `options.install` still replaces the command; a release newer than the ones whose files progon reads on the way runs without them and the summary says why; the version a run used is in the summary, `tool: mutmut 3.10.0` (a `--split` group's once when its parts agree, else per part), and in `report.json` `meta.tool`, for StrykerJS too; a StrykerJS run that ends on an error of its own before its report names that error as the reason, also of the partial result it left (StrykerJS 10.1.1 with TypeScript 7.0.2: `TypeError: ts.parseConfigFileTextToJson is not a function`) (client/docs/profiles.md) (progon-56)
- Changed: with a server that names `token_stdin` (server 0.11.0) the grant token goes on the first line of each command's stdin instead of `--token` on the ssh command line; an older server gets `--token` as before, also a release left owed when the server was since replaced by an older one (`hello` names no `token_stdin`) (server/docs/protocol.md §3) (progon-45)
- Added: a summary's `FAIL` line names the failure's place when the report has it, `FAIL <suite> <test> at <file>:<line>: <first line>` (a first line that starts with the same place says it once, its column kept), and the failed subtests of one test share one line, `FAIL <suite> <test>: N subtests failed, first: ...` (a Node test known by its id, so two tests of one name stay apart); the 30-line limit counts these lines (progon-47.3)
- Added: a mutation run without `--split` whose estimate (the speed of the earlier runs, as `--split auto` takes it) exceeds `timeout_seconds` is split as `--split auto` would split it, in one line `split into N parts: the estimate exceeds the timeout (...)`; `--split N` decides the parts and `--no-split` keeps one run, only warned about; in the foreground, Ctrl-C or SIGTERM, from before its first part starts, cancels every part as it cancels one run, and a part not started yet ends cancelled without starting; `last` names the group of a split run whose part was made last, so `wait last` is the whole run's exit (progon-47.4)
- Added: a mutmut run keeps the whole diff of each survived, untested or timed-out mutant in its report (`diff`, whatever its length), taken on the VM while `mutants/` still exists; `progon show <run> --survived` and `--timeouts` print the lines it removes and adds under a mutant whose `source -> replacement` does not say all of the change, `--json` has the whole diff; a mutant left without its diff (the run ended before it was taken, or its record was cut) is counted in a note of the run (progon-100)

### 0.16.0 - 2026-12-04

- Fixed: the runner's activity watchers (a step's log, the test stage's console) run with their output nowhere, so their `sleep`, which outlives a watcher stopped with it, no longer holds the runner's output open for up to 5 s after the runner ended; the client's own script tests take less than half as long (progon-98)
- Added: the runner keeps a journal of its cgroup's CPU in `results/progon/cpu.tsv` (cpu.stat's periods, throttled periods and time, and the `some` PSI totals of its cgroup and of the VM at each stage boundary and at its end), read back as `meta.runner_cpu`; a run that timed out or failed says, over the stage that timed out or else the tests, `cpu: the run hit its own CPU limit in X% of its CPU periods` above 25% of its periods (over at least 10 s and 100 periods), else, when its own cgroup waited above 25% of the time, `cpu: the VM was CPU-saturated: the run's tasks waited for a core P% of the time below its own CPU limit, the VM's Q%` if the VM's tasks waited above 25% too, `cpu: the run's tasks waited for a core P% of the time below its own CPU limit` if not; `show --infra` and `show --infra --json` always have the runner's CPU, the VM's pressure included (progon-108)
- Fixed: this repository's own mutation run (`progon client mutation`) gets past mutmut's initial test run again: the test that runs `client/bin/progon` in a process of its own over a FIFO is left out under mutmut, as the other tests of such processes are (`client/setup.cfg`) (progon-109)
- Fixed: a Stryker.NET run whose project config names the reports (`report-file-name`) reads its JSON report under that name, read as Stryker.NET 5.2.0 reads it (the `stryker-config` object only, a `.json`/`.html` extension taken out) in the runner's copy of the config the run used (a file of the project only, kept with the results; a name that is no plain file name of the reports folder is none), and no other file in its place; a name progon cannot read (a YAML config) leaves the one JSON report of the mutation-testing-elements schema there, several read as no report with how many (client/docs/profiles.md) (progon-97)
- Added: a Stryker.NET run under VSTest with a `Killed` mutant and a test its test host log records as failed with `System.OutOfMemoryException` says its Killed results may come from the managed heap running out; statuses and the verdict stay as Stryker.NET gives them, and Microsoft Testing Platform shows nothing of it (client/docs/profiles.md) (progon-94)
- Fixed: a record of a mutation-testing-elements report (Stryker.NET, StrykerJS, gomutants) whose fields are not of the schema's types (a `location` that is no object, a line that is no number, an unknown status, ...) no longer fails the whole report: it is counted unreadable, its mutant `Pending` (`result lost`) when its id can be read (`Ignored`, out of the plan, when its status reads so), a mutant of the plan not listed (`unlisted`) when not (out of the plan when its status reads `Ignored`), and the run is partial; such a record of StrykerJS's incremental file never disputes an event's result, and an event of no result does not hide it; its neighbours are read as before (client/docs/adapters.md) (progon-99)
- Added: mutmut 3.10.0 is a version whose `.meta` progon reads (its exit codes, their map and its `.meta` are 3.9.0's), so a run of it that dies before `mutmut results` keeps the results measured on the way instead of the counter only; the e2e `mutmut-death` project runs it (client/docs/profiles.md) (progon-110)

### 0.15.0 - 2026-12-03

- Fixed: a broker refusal names its details from a server that keeps them, in `show --infra` and in the reason of a run `broker_refusal = "fail"` stops (`budget_exceeded`: the used, requested and limit CPU and memory), on one line: what is not printable in their names and values (line breaks, control characters, bytes that were not UTF-8) is shown as a space, the diagnostics keep them as they came; the reason stays within 300 characters by shortening the message first, and is cut at its end only when the details alone do not fit (`show --infra` is not shortened); `report.json` `meta.broker.first`/`latest` carry `details` (client/docs/model.md) (progon-105)
- Fixed: mutmut `--since` from a source below the top of its git tree (`root` in a subdirectory of the repository) reads the base of a file's removed lines again: it no longer selects every function of the file with the note `cannot be parsed here (ProgonError)` (progon-106)
- Fixed: the live counter of a mutmut run with name patterns (targets, `--since`, a split part, a pattern in `args`) and its estimate count done, survived and the total over the mutants mutmut measures, as its own code selects them, no longer over every mutant of the package (`mutants: N/62930, ~73h left`); with a `wrapper`, or without such a count, the counter stays mutmut's (client/docs/profiles.md, "mutmut, the live counter") (progon-107)

### 0.14.0 - 2026-12-03

- Fixed: the history of an accepted survivor no longer reads a part of a split run whose plan.json cannot be read as a run of its own: it counts only with its whole group, once every part is finished (progon-103)
- Added: `progon accept <run|group> <handle>... --reason TEXT` accepts survivors no test can or should kill into `accepted/<project>.json` beside the run's profile, written only inside the git repository of the working directory under its directory's lock; every argument is checked first and a refused one refuses the command, each named with its code (client/docs/model.md, "Accepting survivors") (progon-103)
- Added: `progon show <run> --survived [FILE] [--all] [--json]` of a finished run gives each mutant its handle, hides the survivors the registry accepts (`--all` lists them with their state), marks ambiguous ones and those a later run killed or timed out (`history unverifiable` when it cannot tell), and ends with the counters and the commands to see reasons and to accept; without a context, a usable registry or the profile it hides nothing and says why (client/docs/model.md) (progon-103)
- Added: `progon show <group|part> --survived` of a group whose parts are all finished hides accepted survivors with the group's handles (a part's id: the part's mutants, a twin in another part ambiguous); a run or group not finished, and the live view, stay unfiltered with one line that names what is not finished (in JSON, `warnings`) (progon-103)
- Added: the summary of a finished mutation run or group ends with the counters of accepting, the stale entries and the hints to see reasons and to accept, listing no survivor, and neither counters nor hints when its mutations never ran (the tool's initial test run failed), one line instead when its data names no mutant (counter or none); `summary.txt` and `notify_command` keep them as at the end, `show`, `wait` and `status` count them again from the current registry; a group with a lost part filters nothing and its summary names the part, one with an unknown part has no summary and `status` and `wait` name the part; the verdict, score and exit code never depend on the registry (progon-103)
- Added: `progon show <run|group> --survived --new` counts its classes over every survivor as before, then leaves accepted survivors out of the text and marks those a later run killed or timed out in any class; its JSON keeps `mutants`, `known` and `nothing_to_compare` and adds `acceptance` (progon-103)
- Added: `progon show <run|group> --accepted [FILE] [--all] [--json]` prints the registry's path and the entries a finished run decides on (matched, ambiguous, stale; `--all` adds those not in the run), each with its id, reason and drop command; `--all` goes only with `--survived` (not `--new`) or `--accepted`, `--accepted` with no other view, else exit 64 (progon-103)
- Added: `progon accept <run|group> --drop <handle|entry id>...` drops accepted entries, all or none, under the same lock; one entry named twice (also by its handle and its id) is refused (progon-103)
- Changed (incompatible): `accept` is a command: a profile named `accept.toml` is refused at stage `profile`; rename the project (progon-103)
- Fixed: a Cosmic Ray mutant read from the session (a run without its dump) has the operator the dump gives: the session's arguments, a JSON string of their JSON text, no longer add ` "{}"` to it, so its fingerprint is the one of the dump (progon-103)
- Fixed: a registry entry whose `digest` is not the one of its `fingerprint` makes the registry unusable (`registry-unusable`), so it can no longer hide another mutant (progon-103)
- Fixed: `progon accept` and `accept --drop` of a finished run or part whose report is missing or broken refuse with `not-finished` naming it and exit 64, no longer a traceback or a refusal without its code (progon-103)

#### Upgrade notes

- This release breaks a contract (RELEASING.md: a `MAJOR` change, which bumps `MINOR` while the version is 0.x): `accept` is a command now, so a project whose profile is `.progon/accept.toml` is refused at stage `profile`; rename that profile (progon-103)
- A project that accepts survivors commits `accepted/<project>.json` beside its profile; the registry is never part of a run's snapshot or of a `--since` change, so accepting changes no run's input (progon-103)

### 0.13.0 - 2026-12-01

- Added: the runner keeps a journal of its cgroup's memory in `results/progon/memory.tsv`: `cgroup v2` (or `cgroup none` and nothing more), a `periodic` line every 2 s when peak, limit or the OOM counts changed, `phase <stage> begin|end` lines, and a `final` line once its processes were stopped, also when a stage fails or a stop ends it; only appended to (client/docs/model.md) (progon-95)
- Added: the runner records the raw wait status of the process it starts for a mutation tool (gomutants, mutmut, StrykerJS, Stryker.NET, and Cosmic Ray's `baseline` and `exec` apart) in `results/progon/test-exit.status`: `exit <code>`, `signal <N>` or `unknown`, read from the process while it is a zombie, so a death by a signal is no longer only an exit code of 128+N (client/docs/adapters.md) (progon-95)
- Added: a mutation run that ended before its tool (a timeout, `progon cancel`, a stop by the broker, a runner or tool that died) keeps what its tool wrote on the way: the summary says `mutation: measured N of M (reused R): ...; data <partial|counter|none> (<why>)` in place of the score line when its data is not complete, and `cause of death: <cause>; <observations>` from a closed list (`timeout`, `cancelled`, `stopped by the broker`, `tool killed by signal N`, `undetermined (exit N)`), never made up from an exit code of 128+N; `report.json` has `mutation.completeness`, `source`, `plan_size`, `reused`, `unlisted`, `unreadable`, each mutant's `pendingReason` (`not reached`, `result lost`, `memory`, `signal`) and `meta.death` (client/docs/model.md) (progon-95)
- Added: incomplete mutation data (a mutant not measured, or kills no evidence binds to a mutant's attempt) is `NOT GREEN (incomplete mutants)`, exit 1, never GREEN (progon-95)
- Added: when the kernel killed processes of the runner for memory, one line `runner memory: peak X of Y, N process(es) killed for memory` (the last known peak and the limit for a runner that died at once, `memory measurement unavailable` when nothing was measured), with the warning `Killed/Timeout results may be affected by memory kills` or `... by signal kills` when no evidence binds a kill to a mutant, and the adapter's advice; `show --infra` always has the runner's memory (progon-95)
- Added: adapters declare files their tool writes in the project as it goes, which a server that takes them returns with the results (`.progon-export/`); a server without them leaves the live counter, and the run is otherwise as before: Cosmic Ray's session (8.9.0), gomutants' cache (v0.7.3, v0.7.4), mutmut's `.meta` (3.8.1, 3.9.0), StrykerJS's `event-recorder` events (10.1.1) and Stryker.NET's live HTML report channel (4.16.0, 5.2.0, with `curl`) give a run that died its mutants measured so far, with M from the tool's plan; a configuration the adapter does not know runs as before, with one line (client/docs/profiles.md) (progon-95)
- Added: a mutant whose tests died of a signal the tool did not send for its own timeout, on evidence bound to its own attempt (Cosmic Ray's and gomutants' test runs, mutmut's SIGSEGV exit code, StrykerJS's runner crash), is `Pending`, `signal`, not Killed; a kill no evidence binds leaves the statuses as the tool gave them and the run warns (progon-95)
- Changed: a `--baseline` run keeps no state after kills for memory or by a signal that no evidence binds to a mutant, or with mutants it could not identify or read; the kept files of Cosmic Ray, gomutants, StrykerJS and Stryker.NET drop the mutants the run did not measure, so the next run tests them again (progon-95)
- Changed (incompatible): `progon show <run|group> --survived | --timeouts | --errors --json` gives an object `{completeness, incomplete_reason, done, plan_size, mutants}` instead of a bare list of mutants, so an empty list of incomplete data is told from a complete one (client/docs/model.md) (progon-95)
- Added: the acceptance set runs each mutation tool on a project made to die: a test process killed by a signal, `--timeout`, a test host out of memory (e2e/README.md) (progon-95)
- Docs: a mutmut run killed for memory: `process_isolation = "forkserver"` and `forkserver_warmup = "none"` in the project's mutmut config, narrowing with `only_mutate` and `pytest_add_cli_args_test_selection`, and how a mutant killed for memory shows in the summary (`RuntimeError`, not measured) (progon-87)

#### Upgrade notes

- This release breaks a contract (RELEASING.md: a `MAJOR` change, which bumps `MINOR` while the version is 0.x): `progon show <run|group> --survived | --timeouts | --errors --json` prints an object `{completeness, incomplete_reason, done, plan_size, mutants}` instead of a bare list; a script that read the list reads `.mutants` now, and `completeness` tells an empty list of incomplete data from a complete one (progon-95)
- Kept tool state of an earlier client is used as it is, with no migration; a `--baseline` run of this client keeps no state after kills no evidence binds to a mutant, or with mutants it could not identify or read (progon-95)
- A server older than 0.8.0 takes no declared exports: a mutation run that dies there keeps the live counter only, and says so; install server 0.8.0 for per-mutant partial results (progon-95)

### 0.12.2 - 2026-11-30

- Fixed: a stop of the test stage (a broker refusal with `broker_refusal = "fail"`, `progon cancel`, the run's timeout) keeps the project's reports the profile names: the runner stops every process of the tests (also a script `timeout` runs in a group of its own), then copies the reports into the results as the end of the tests would have (the shell adapter's `junit` files, the jvm adapter's JUnit reports), all of it with the removal of the fixtures within the 10 s of docker stop; a report the stop cut off is a failure `(report) <path>` beside the others, the shell adapter's script the stop ended a failure `<script> (stopped)` with the end of its output; a report of the snapshot the run could not remove fails the collection instead of counting as the run's; the verdict stays what the stop makes it (progon-82)

### 0.12.1 - 2026-11-29

- Fixed: a VM the network kept from answering (a connection reset or refused, as sshd's MaxStartups does when many runs start at once) no longer ends a quota wait at once with `no_server_reachable`: it is asked again, or probed after its backoff, until a VM grants or the wait ends; an acquire it did not answer is asked again on it (progon-79)
- Changed: the e2e set runs at most 12 rows at once, a second apart (`e2e/run.sh --parallel N`) (progon-79)
- Changed: a source's symlink is taken into the snapshot as a link when it points inside its source (by its text and as it resolves through every link on the way), instead of failing the run; one that points outside or at `run.netrc_file` is refused with its name and text, exit 64; the same for both sides of a `--since` change, whose link counts one line and is never read through; kept tool state with a link (a single state file too) is not saved and is refused when restored (progon-67)

### 0.12.0 - 2026-11-29

- Added: the `jvm` adapter, Gradle and Maven running tests on the JUnit Platform (JUnit 5/6, Kotest, Spock 2): every JUnit report the run wrote, wherever the build puts it, a failure placed in its own module's source file (Java, Kotlin, Groovy), retries as flaky passes or one failure (Gradle's attempts told apart by its own test names and executors, not by display name), a test source the compiler rejects as a `(build)` failure, a step that failed for another reason (a dependency, another module's compilation, a crashed or timed-out test JVM, too many flaky tests) as a failed stage named by its step next to the other modules' results, a run whose reports do not hold what ran (a report disabled, overwritten or outside the project, per Maven module; a report the project merged by display name; a narrowed Gradle task that ran nothing next to one the build ran for it) never green, a failure whose retry is skipped a failure, Maven's quiet or log-file options refused, narrowing in the build's terms (task paths each with its own `--tests`; `-Dtest`, `-Dit.test` and `-pl`), a selection matching nothing "no test executed", Surefire and Failsafe, caches inside the run, the project's wrapper first, live progress per test (Gradle, through an init script that changes no file of the project) or per class (Maven); a Maven run whose console does not show the end of its build (a quieted log, a log sent elsewhere) is not green, a report in a JUnit XML directory several Gradle tasks share is no one task's, a failed Gradle task's module is its project's own directory (progon-31.6)
- Added: the run's image in `report.json` (`meta.image`: reference, id, registry digest, when its tag was last checked, `refreshed`, `check_failed`) and an `image:` line in the summary; a run starts from the image id the server answered, not from the tag, which another grant's check may move meanwhile (progon-66)
- Fixed: a Stryker.NET run of named targets with `--since REF` (or the default diff) mutates the changed lines within its targets, as a diff run without targets does: it used Stryker.NET's own `--since`, which takes build output (`bin/`, `obj/`, another `BaseIntermediateOutputPath`, `TestResults`) for a change of the test project and then mutated every file of the targets, the unchanged ones too; progon no longer passes `--since:` to Stryker.NET (progon-54)
- Fixed: a gomutants target ending in `.go` is what the go tool takes it for: a file when that path from workdir is a regular file (`main.go`, `main.go:3-9` of the root package: its line range was refused, and the file alone went to the tool as an import path, which measured no mutant), a package when it is a directory (`./codec.go`), else an import path (`example.com/m/x.go`, even when a path from the repository root names a file); a file the go tool leaves out of every package (`_generated.go`) is refused instead of mutating its directory's package (progon-55)
- Fixed: every stage has `XDG_RUNTIME_DIR` (a directory of the run's own, mode 0700) unless the image or the profile names one: the run's uid has no passwd entry in most images, and the .NET 8 SDK's named mutexes look the user's runtime directory up through it, so its first `dotnet` command failed with `NuGet-Migrations`; not when the environment names a session bus (`DBUS_SESSION_BUS_ADDRESS`: systemd's user scope reads `XDG_RUNTIME_DIR` first), and an empty `XDG_RUNTIME_DIR` of the profile keeps it unset (progon-59)
- Added: release debts: a grant whose release failed (no answer from the VM) or whose client died is released by the next progon command on the same machine (a run, `status`, `list`, `wait`, a background run's supervisor) with its token, kept in `<home>/grants/<grant_id>.json` (mode 0600) from the acquire until the release or the grant's expiry; the `release` stage names the grant, its VM and when it expires (progon-63)

### 0.11.2 - 2026-11-29

- Fixed: progon's unittest runner runs on Python 2.7 and 3.6 again: since 0.9.2 it called `time.time_ns` (Python 3.7), and a unittest run on an older Python ended before its tests; it uses nothing newer than those versions now; e2e runs both unittest modes on Python 2.7 and 3.6 (progon-71)

### 0.11.1 - 2026-11-29

0.11.0 was tagged but never published: two tests failed in its release run (the fix below). 0.11.1 ships everything listed under 0.11.0. (progon-31.10)

- Fixed: the php adapter's tests of Composer's installation run with only their own stand-ins on PATH: on a machine with its own `composer` (a CI runner), it answered instead of them and the tests failed (progon-31.10)

### 0.11.0 - 2026-11-29

- Added: the `php` adapter: PHPUnit (the default) or Pest (`runner = "pest"`) from the project's `vendor/bin`, with `composer install` in preparation (Composer's caches in the grant's working directory): results from the JUnit report, skip and incomplete reasons, Pest's todo and each test's issues (risky, deprecations, warnings, notices) from PHPUnit's event log, issues failing their test, when they are all a failed run has, as PHPUnit 13.4.8 computes its settings (the configuration the run read, `failOnAllIssues`, `--do-not-fail-on-*`, deprecations by trigger, ignored issues), a run-level PHPUnit warning as a `(phpunit)` failure with its whole message, a class's errored or skipping `setUpBeforeClass()`, Pest's bootstrap that does not parse as `(load)`, places from the trace in the tests' own tree (a trait's or a helper's assertion, the test's call into `src/`), data sets as tests of their own, narrowing by `--filter`, `--group`, `--exclude-group`, `--testsuite` and paths, a selection that matches nothing as no test executed, a test file that does not parse as a `(load)` failure at its place, a PHP fatal error failing the test PHP stopped in, live progress from TeamCity messages; live progress with the total of tests PHPUnit and Pest announce; a green run needs every report whole (the exit recorded, the event log ending with PHPUnit Finished and that exit, the JUnit report holding every test that ended), a stopOn setting that ends a run early with no failed test is not green; the event log with telemetry, its events told apart whatever their messages hold; the configuration's failOn/stopOn/<source> settings read when the tool starts, never the whole file; suppressed issues as <source> counts them, <source> filters progon does not follow explain no exit; setUpBeforeClass failures and tearDownAfterClass errors; a PHPUnit class Pest runs; Composer's installer checked against its published SHA-384 (progon-31.10)

### 0.10.0 - 2026-11-29

- Added: the Node test runner (`runner = "node"`) and Playwright Test (`runner = "playwright"`) in the `js` adapter: results from progon's reporter of the Node test runner and Playwright's JSON report, live progress per test (reporters of progon's for Node and Playwright, a retry's outcome replacing the earlier one), a failure's place at its assertion or hook, skip and todo reasons, a file that does not load as `(file)` next to the others, TypeScript by type stripping or the project's loader with source maps, Playwright's retries as flaky passes or one failure with the attempts, one result per test and project, narrowing in each runner's terms (files, `--test-name-pattern`; files and `file:line`, `--grep`, `--project`), a selection matching nothing "no test executed" (in the live progress too), a describe whose hook failed and a test marked to fail that passed as failures, a web server or a browser that does not start failing the run (Playwright's own launch error, not a mention of it), the traces and screenshots of failed attempts in the run's results and in `progon show --failed` (progon-31.12)
- Changed: the Node test runner's tests come from records progon's reporter writes (each test by its file's process and id, Node's end of each file and of the run), not from its JUnit report: a run whose records do not answer for what ran (a file that exits before its tests, a record lost) fails; a test named like its file, an empty describe, a file's own `after` hook, a helper's subtest, a `workdir` below the root and a path with parentheses are read right; `--test-isolation` other than `process` is refused; Playwright's live progress comes from a reporter of progon's (outcome against `test.fail()`, `repeatEach` copies apart), a launch error's words from a test are its own failure, the narrowing's files come before the profile's `--project`; Vitest and Jest take `-t` as before (progon-31.12)
- Fixed: the Node test runner's records answer for a run only whole (the reporter's count of each kind, Node's own count of tests and files, no unreadable or doubled record; a Node without `entryFile` is said); a Playwright browser that did not start in a fixture of the project's is the browser not starting; a test failed then skipped on its retry is a failure; `--grep` reaches Playwright as one argument (progon-31.12)
- Fixed: a run whose adapter names why the tool failed (a failed test stage from its output; a failed stage of another step does not) shows that stage alone; before, "test command exited N without a failing test in its report" came next to it (progon-31.12)

### 0.9.2 - 2026-11-29

- Fixed: a failed subtest of a unittest test with a docstring is named by its test's id, with its message in brackets and its parameters, and belongs to its test, in both unittest modes (before, it was named by the docstring's first line, in suite `.` in discover mode); a subtest of `subTest("msg")` belongs to its test too (before, `[msg]` stayed in its test's name); so `--baseline-without` finds it among the tests that fail without the patch. The baseline holds only when such a test exists: failures without the patch that no test of the main run answers for are named, and the baseline does not hold (before, "holds ... (0 test(s) fail without it)") (progon-68)
- Changed: unittest's tests and subtests are named from the outcomes progon's runner records (`test.id()`), the verbose text only where a run did not record them all; a baseline that would match tests the text names only by where their lines stand says `CANNOT TELL` (`BASELINE NOT CONFIRMED (cannot tell)`) instead of holding or not (progon-68)
- Fixed: progon's unittest runner calls no code of the tests unittest would not (a test's `id()`, an exception's `__str__`, a subtest parameter's `repr`): a run with it is the run without it, a file run by its absolute path; its records answer for a block only when every run unittest reported there recorded every outcome; a baseline matches unittest tests by their full id (two tests of one short name in a file stay two); a class or module fixture keeps its phase in its name (progon-68)

### 0.9.1 - 2026-11-29

0.9.0 was tagged but never published: a test failed in its release run (the order of retried tries, fixed in this release). 0.9.1 ships everything listed under 0.9.0. (progon-70)

- Fixed: live progress lists the failed tries of retried tests (nextest, the shared JUnit layer) in the order they first failed, with every awk: they were in the awk's own array order, which gawk and busybox awk do not keep (progon-70)

### 0.9.0 - 2026-11-29

- Added: the `rust` adapter: cargo-nextest (the default; its JUnit report through a profile of progon's own, the project's `.config/nextest.toml` untouched, doctests with `cargo test --doc` after it, a build first (`cargo test --no-run --message-format json`: each test binary's package and target, each compiler error's package), each step judged by its own exit and log, nextest's summary required and checked against the report, every step's report required whole (the build's `build-finished`, the ignored tests' list, a block with its result for every binary and crate: never green without them), the ignored tests of the selection from `cargo nextest list`, cargo-nextest 0.9.131 or newer) or `cargo test` (`runner = "cargo-test"`, libtest's output, checked against its counts): failure places from the panic, from the repository root, the assertion and its values as the message, retries with their attempts (a test failed by `flaky-result = "fail"` too), timeouts, suites as nextest names them from `cargo metadata` (a library's and a binary's tests apart), a build that fails as a `(build)` failure per package at its own compiler error (from cargo's JSON), cargo arguments (`args`, `--cargo-profile` in every step's form) and nextest's (`nextest_args`, each option in its own form), narrowing by name filters, packages (`-p`), filtersets (`-E`, a filterset of packages with their doctests) and `--run-ignored`, a selection that matches nothing as no test executed, the whole workspace unless narrowed, caches in the grant's working directory (progon-31.8)
- Added: live progress may carry a total of tests (`total.tsv`): `progon status` and the live lines show `tests: <done>/<total> done`; the shared progress filter counts a retried test by its last try (`attempt`, `settle` rules) (progon-31.8)
- Added: the shared JUnit reading gives a failed case with `<flakyFailure>` (passed a retry, failed by the tool's policy) its attempts, `flaky` and the place of its first failed try, and a `<failure>` with only a `type` that type as its message; the progress filter's `skip-planned` rule and a suite `suffix` (progon-31.8)
- Added: e2e expectations `suite_min_passed` (a lower bound per suite) and `[[row.test]]` (one test's status, attempts and flaky) (progon-31.8)
- Fixed: `progon status` and the live lines show `tests: 0/<total> done` as soon as the total is known, before a test has finished (progon-31.8)
- Fixed: a Rust panic header with the thread's id (`thread 'x' (290) panicked at`, Rust 1.89+) is no longer the message of a failure read from JUnit (progon-31.8)

### 0.8.0 - 2026-11-29

- Fixed: every measured mutmut mutant has its source file and line, not only the survivors: killed, timed-out and untested mutants were at line 0, and a method's mutant without a place pointed at a file made of its name (`calc/core/xǁMeterǁ__init____mutmut_1.py`); the runner reads each mutant's file and line from mutmut's own per-file data (the line from the diff, in one process, with a mutmut that keeps no spans), finds a method in its own class and a nested function in its function, and names any mutant whose line cannot be told in a note instead of showing it at line 0 (progon-58)
- Changed: a mutation run without targets, `--since` and `--full` mutates the diff to the main branch: the fork point of `options.since`, else of `origin/HEAD` (as the branch it points to), `main` or `master`, working tree included, as `--since` does; it says so before it starts (`mutation: the diff since the fork point <commit> of <ref> ...`). Named targets mutate exactly the targets, `--since REF` overrides the base, and the new `--full` mutates everything (the profile's targets). The implicit diff needs one `[[source]]` at `dest = "."` and the fork point in the local history: a shallow clone without it, or a base that does not exist, is a usage error naming `--full`, never another base (progon-46)
- Changed: a diff run with nothing the tool mutates (no changed line, only files the tool does not mutate, nothing under `since_paths`) is the verdict `NOT GREEN (nothing to mutate)` with the hint `--full`, exit 1, before any VM and without a run; it was a usage error (exit 64). `progon check` prints the reason and exits 0 (progon-46)
- Changed: the tool's kept state (gomutants cache, StrykerJS incremental file, Cosmic Ray session) is used only by a full run that asks for it: `--full --baseline`, or `--full` with the new `options.baseline = true`; every other run runs the tool without state and keeps none. `--baseline` with targets, `--since`, without `--full`, for mutmut or with `incremental = false` is a usage error; `--fresh` applies to such runs (progon-46)
- Changed: before kept state is reused the client drops every result other than Killed and Timeout from the run's copy (Survived, NoCoverage, errors; gomutants LIVED, NOT VIABLE, EQUIVALENT), so those mutants are always tested again; the line before the run and `meta.state.dropped` say how many. StrykerJS's survivors were dropped in the runner with `node` before; that script is gone (progon-46)
- Added: `--full --baseline` for Stryker.NET (checked with 5.1.0): `--with-baseline` on a git repository progon makes in the runner (an empty root commit as the base, so every file is compared with the kept report; git in the image, `git_history` not needed), with `--version progon` (Stryker.NET refuses a baseline without one), the report kept as `stryker-net-baseline.json` and re-keyed by the client relative to its `projectRoot`, as Stryker.NET's baseline filter looks files up (it saves them under their full path, so its own report never matched). A reused Killed result is Stryker.NET's match by source text and mutator, also after a covering test changed (progon-46)
- Changed: a Stryker.NET diff run without named targets (the default, or `--since REF`) hands Stryker.NET `--mutate` spans of the changed lines of every changed `.cs`/`.fs` file that may be the product's (not under obj/ or bin/, not certainly a test project's: the nearest project file of its directory is the only one there and a test project of the args' `--test-project`, else of the config's `test-projects`, else of workdir), instead of its own `--since:`, which mutated every mutant of a changed file, and of every file once a non-C# file of the test project changed; which project compiles a file stays Stryker.NET's to decide (a file a project includes from elsewhere, `<Compile Include="../Shared/X.cs">`, also from another project's directory, is given in the form Stryker.NET knows it by in that project, with that project's `mutate` and the profile's exclusions in the same form, and is reported under its own path; project files are read as XML, `Include` as MSBuild does, paths escaped for Stryker.NET's globs; compile items progon cannot tell, in `.props`/`.targets` among them, give every changed file in the form of every project, with a note). The profile's `selection.default` and the config's `mutate` (matched as Stryker.NET matches it: the full path, the path from the compiling project) take the files and their ranged includes cut the spans; exclusions are passed on as they are, a file or span dropped beforehand only when an exclusion holds it whole. The spans are checked by checksum before the tool starts (each `--split` part its own files); a changed file whose spans cannot be counted is a usage error. In every Stryker.NET run the config's own `baseline` is left out unless the run is `--full --baseline`, and in diff and `--full` runs its `since` is turned off too; the config is the one Stryker.NET reads (`--config-file` in any form, `stryker-config.json`/`.yml`/`.yaml`, JSON with comments) and a YAML or unreadable one is refused in every run. `--mutate`/`-m` in `options.args`/`options.command` is refused in diff and target runs, `--since`/`--with-baseline` there always, `--config-file`/`--test-project` in `options.command` always. With `since_paths`, a file moved with plain `mv` (not staged) is a rename too (progon-46)
- Added: the mutation options `since` (the base of the default diff) and `baseline` (`--full` runs reuse state) (progon-46)
- Fixed: a pytest selection that matches no test (`-k no_such_test`: exit 5, no tests collected, a report of no test) is NOT GREEN (no test executed), exit 1, when pytest's report says zero tests and its summary line counts no test that ran (with warnings, quiet too); before, an infrastructure failure ("test command exited 5 without a failing test"); an exit 5 a plugin gives (`pytest.exit`, or set after the tests) fails the run as before, and so does any other exit without a failed test (progon-61)

#### Upgrade notes

- This release breaks a contract (RELEASING.md: a `MAJOR` change, which bumps `MINOR` while the version is 0.x): the meaning of a mutation run without arguments and of the kept tool state changes (progon-46)
- `progon <p> mutation` with no arguments now mutates only the diff to the main branch. For the former full run add `--full`; commands with targets or `--since` keep their base; what changes for them is the exit of an empty diff (below), that no run reuses state without `--baseline`, and Stryker.NET: `--since REF` (without named targets) no longer mutates whole changed files, nor every mutant of the project when a test project's non-C# file changed, but only the changed lines, within the profile's targets and the config's `mutate`. A project whose main branch is not `origin/HEAD`, `main` or `master` sets `[kind.<mutation>.options] since = "<branch>"` (progon-46)
- Kept state is no longer used by default. To keep the former reuse of earlier results in full runs, run `--full --baseline` or set `options.baseline = true`; diff, `--since` and target runs no longer read or update it (the kept files stay in `<home>/state/` until a `--baseline` run uses them) (progon-46)
- A script that took exit 64 from a mutation run on an unchanged tree as "nothing to do" now gets exit 1 with `NOT GREEN (nothing to mutate)` (progon-46)
- Profiles that set what progon now chooses are refused (exit 64) and need a change: StrykerJS `--incremental`/`--incrementalFile` in `options.args` or `options.command` (drop them; `--full --baseline` reuses results); Stryker.NET `--since`/`--with-baseline` there (use `--since REF` on progon's command line, `--full --baseline`), `--mutate` there for a diff or target run (move the patterns to `selection.default` or the config's `mutate`, or run `--full`), `--config-file`/`--test-project` in `options.command` (move them to `options.args`), and a YAML `stryker-config` (convert it to `stryker-config.json`; comments are fine) (progon-46)

### 0.7.1 - 2026-11-29

- Fixed: a failed unittest test's message starts with the line of the exception the failure ends with (`AssertionError: Tuples differ: ...`), and what unittest prints after it stays below it: a diff, an embedded traceback (of a chain too), captured output (`-b`); a chained exception's message is its last one's, also without frames, an exception group's its group line, a failure without a frame its first line, a file that failed before its tests its traceback's exception or, refused by unittest, the reason; unittest runs under progon's runner, which records each failure's exception before unittest formats it, so a cause that embeds a traceback is not taken for the failure; before, the last line (a diff marker such as `?  ^`) was the message and the summary's FAIL line, for `assertEqual` of tuples, lists and strings, in both unittest modes (progon-52)
- Fixed: a Go failure's place is a path from the repository root for an assertion (`t.Error`, `t.Fatal`, a subtest's, one in a helper of another package or module), a skip, a build failure and a panic in `init` or `TestMain` too, also in nested modules, a `go.work`, a directory whose path holds a space, with `-trimpath` (packages only depended on and modules required at a version too), with build tags or `-race` and through a `wrapper` that changes the directory; a `t.Log` before the failure is not taken for it (Go 1.27 marks a failure's lines, a long one's fragments too; before, a panic's frame goes first); where the data does not tell a place, the path stays as go test printed it; before, an assertion had only its file name and a build failure a path relative to `workdir`. go test runs with `-fullpath` where the image's go has it (1.21), the wrapper still runs go test alone and once, and the runner keeps, from its own go, the listing of the packages go test reported and their dependencies (`go/packages.tsv`) and its directory (`go/workdir.txt`) (progon-60)
- Added: the acceptance set, `e2e/run.sh` (e2e/README.md): a real project for every adapter and mutation tool (the client's samples, projects of its own and pinned external repositories), run through progon on the VMs with the latest tool versions (images pinned to the digest their tag has now, each run printing the versions it used) and compared with expectations written from the tests' design: identity of the run, verdict and exit, the summary's counters and FAIL lines, failures with file, line and the first message line, skips with reason, failed stages, every mutant against the tool's own report of the run, `--since` on a known change; one table; exit 0 when every row matches (known mismatches of filed defects aside), 1 on any other mismatch, 2 when the set is not whole or cannot run; `--each-vm` runs it on each VM alone (progon-50)

### 0.7.0 - 2026-11-29

- Added: `progon <command> --help` (or `-h`) and `progon help <command>` print that command's arguments for `show`, `status`, `wait`, `cancel`, `list`, `check`, `update` and `version`, before any configuration is read; `progon <project> <kind> --help` prints the run usage (after `--` it stays the test tool's); a reference that starts with `-` is refused as an option, never looked up as a run id (`progon wait --help` said "no run or group matches '--help'"); in `show` `-h` is help in an option's place, `--json` aside (`show <run> --skipped -h` and `show <run> --skipped --json -h` filter by `-h`), and after `--` nothing is read as a view (`show <run> --skipped -- --slow`, `show <run> -- --failed` for a test so named); `show --help` shows the views of a run and of a group apart; `--profile= F` and `--profile F` both take `F` as the profile, also when it is `--help`; `progon help wait`, `progon help start` and the runbook show waiting for several runs with one `progon wait <run> <run>...` instead of a polling loop (progon-28)

### 0.6.28 - 2026-11-28

- Added: the `cosmic-ray` mutation adapter (Cosmic Ray 8.9): `--since` through `cr-filter-git` against the base of the change, the session kept between runs (Killed results reused only while no file of the prepared tree, no mode, link, setting, `$PROGON_ENV` value or tool version changed; kept as digests; survivors tested again), the baseline test run before mutating (a red or broken baseline is a test failure and nothing is mutated), live progress and survivors read from the session, `--split` by module, module-path targets (progon-29)
- Changed: `--since` also takes changes that only remove lines (git's `+N,0` hunks, `deletions` in the change set); before, such a file was left out and a change of only removals was refused; and a changed file whose path has a space or a character git quotes keeps its lines (they were lost) (progon-31.14)
- Added: the `robot` test adapter (Robot Framework 6.1 and 7): results from `output.xml` with the suite, file, line and failed keywords; per-test live progress through a listener; narrowing by `--test`, `--suite`, `--include`, `--exclude` and paths; `test_timeout_seconds` bounds the run (TERM to Robot and its child processes, KILL 5 s later) and names the running test as the timeout, told by progon's own mark rather than an exit code; a failed suite teardown fails its passed tests, also with `--nostatusrc`; narrowing values reach Robot as literal arguments; a selection that matches nothing is "no test executed" (progon-31.14)
- Added: `--since` for `mutmut`: the mutants of the functions and methods whose lines changed, or that removed lines belonged to in the base (`options.since_granularity = "file"`: of the changed files, not their submodules), as mutmut name patterns, one `--split` unit each; patterns that match no mutant end as "no mutant measured" with the reason, while a wrapper's 70/71 and other failures keep their exit (progon-31.14)
- Added: a shared JUnit layer for adapters (`progon/adapters/junit.py`, docs/adapters.md): the dialects of Gradle, Maven Surefire, cargo-nextest, PHPUnit, CTest, the Node test runner, pytest and Vitest, read from real reports; retries (`flakyFailure`, `rerunFailure`) as one test with `extra.attempts` and `extra.flaky`, every test case a result of its own (never merged by name), location hooks (`locate_path_line`, `java_frame`), the runner lines that collect a tool's JUnit files, and a builder of per-test live progress filters from line rules. (progon-31.5)
- Changed: the output of the shell adapter's `junit` option changes for disabled (CTest) and todo (Node) tests and for retried tests recorded inside a case (counted once); the reruns Surefire writes as separate cases (with `@Nested` classes) stay separate results, so a test that passed only on its rerun is a failure; a matching file that cannot be copied fails the collection; details in the next entry. (progon-31.5)
- Fixed: JUnit files read by the shell adapter's `junit` option: a CTest test with `status="disabled"` is skipped (it was passed), a Node todo test passes (it was failed), a test retried inside its case counts once with its final outcome, a failure without a `message` attribute (PHPUnit) or with only a Rust panic header gets the assertion lines as its message instead of the test's own name, a `file` under /work/repo/ is a snapshot path, a locale-formatted `time` is read. (progon-31.5)
- Added: an adapter's incremental state may be a directory (`state_files` entry `name/`, for cargo-mutants' `mutants.out/`): kept as generations switched by one rename (a failed save leaves the previous tree), read without following links, directories and regular files only (anything else stops the run, or on save keeps the earlier state with a warning), every file checked against the netrc; a reader's lock keeps its generation from removal; a tree is kept only when every path the runner listed (NUL-separated) arrived, and no state at all from results not unpacked to the end or after a run that timed out or was cancelled. The kept state now counts toward `snapshot.max_mib` with the sources; its copy stops once the limit is exceeded. (progon-31.5)
- Added: TUnit on Microsoft.Testing.Platform: narrowing with `-- --treenode-filter '/*/*/FooTests/*'` (one per run, also in `options.args`); a VSTest filter expression or `selection.filter` for TUnit, a tree-node filter for another framework or on VSTest, and TUnit next to another framework in one run are usage errors (a narrowed TUnit run got `--filter` and failed with MTP exit 5); the skip reason is read from TUnit's TRX. (progon-31.1)
- Added: real fixtures for NUnit, MSTest, xUnit v3, Expecto (F#) and Reqnroll on VSTest and for NUnit on MTP; Expecto's failure place is read from its message; live progress counts VSTest result lines without a duration (MSTest, Expecto skipped them). (progon-31.2)
- Added: `options.runner = "mtp-bridge"`, chosen by itself without an MTP `global.json` when the test projects of the run are MTP applications with `TestingPlatformDotnetTestSupport` on (TUnit and `MSTest.Sdk` without `UseVSTest` set it themselves; test projects that differ get `vstest` and the note `runner chosen: vstest (set options.runner to override)`): the VSTest-mode `dotnet test` of the .NET 8/9 SDK with the test application's options after `--` and its console shown (it wrote no TRX and the run failed). On the .NET 10 SDK, which refuses MTP 2.x applications in that mode, the run fails asking for the `global.json`; a refused option is named when the test application names it. (progon-31.3)
- Docs: Stryker.NET on its MTP runner (`--test-runner mtp`) is checked with a fixture of a TUnit sample, with the runner's limits; Stryker.NET keeps no incremental state (its baseline reuses a verdict after the covering test changed), `--since` is the faster run. (progon-31.4)

### 0.6.27 - 2026-11-28

- Changed: a client installed as a package (PyPI: `uv tool install progon`, `pipx install progon`, pip) is no longer taken for a checkout. `progon version` names how progon runs (`pyz`, `package <dir>, uv tool`, `checkout`, `sources`); `progon update` of a package runs the upgrade of the tool that installed it (`uv tool upgrade progon`, `pipx upgrade progon`, `python -m pip install [--user] --upgrade progon`); a run prints `progon X is available: <command>` when the VMs serve a newer client and goes on, and stops with exit 64 and that command when a VM refuses its protocol, whatever client version the VM names. A package never replaces its files from the VMs. (progon-42)
- Fixed: a run checks its arguments (also `--split` of a test kind, which was ignored), profile, targets, `--baseline-without` patch, owner, netrc, `vm.env_script` and `ssh`/`scp` before it asks the VMs `hello` for a newer client, however progon is installed; a run they refuse contacts no VM, exit 64. A missing or failing `vm.env_script` (its own exit status) is a configuration error (exit 64; it was stage `server`, exit 2). (progon-38)
- Fixed: a project named after a progon command (`list`, `status`, ...), which could never run, is refused by the profile check (exit 64); the commands themselves work as ever, and their usage error names such a profile. (progon-38)
- Fixed: the mutmut `wrapper` is accepted with a fixture and no `broker = true`, as its message says (a fixture brings the broker). (progon-38)
- Fixed: relative paths in `PROGON_CONFIG`, `run.home`, `run.profile_path`, `vm.env_script` and `run.netrc_file` (from the file or their environment variables) are made absolute against the current directory when the config is loaded, and a background run and the parts of a split run get them as absolute environment variables, instead of reading other files from their run directory. (progon-38)
- Fixed: `progon help start` is listed in the usage. (progon-38)
- Fixed: an unexpected error during a run ends it with a report, a finished state and its grant released (the release is owed from the moment the acquire returns, and neither a failed call log nor a failed progress line stops it), instead of a run left `running`; a main or baseline report of a shape the adapter does not expect is a `collection` failure; an `acquire` reply without a grant id and token counts as no reply (the possible grant is reclaimed, also when no VM grants the run), a build reply without its `image_tag` fails the image stage; a call log or VM memory that cannot be written no longer ends a run between its acquire and release; a run's failed stage `config` (also `client_outdated`, which was stage `server`, with the same advice as the check before the run) is the verdict `CONFIGURATION ERROR`, exit 64; the run is recorded `finished` once its report is written, before it is printed or tidied up; a `[vm]`/`[run]` that is not a table, a non-string `home`, `owner` or `env_script`, and a target glob with an invalid bracket expression are configuration or usage errors. (progon-27)
- Fixed: `progon cancel` signals a run's supervisor only when its process is proven to be the recorded one (its exact start with the boot's id from /proc, else `ps -o lstart`; the signal through a pidfd on Linux), and `status` and `wait` follow only that process: a pid reused after a crashed supervisor is never signalled nor waited for. A run whose supervisor cannot be identified (started by an older progon, or on a system that tells no process start) gets no signal and is not followed: `cancel` and `wait` exit 2 naming the pid, `status`, `list` and a group's parts say `unknown`, and neither `wait` of its group nor `wait --all` gives a verdict for it or counts it as ended (exit 2 with the same line). A run whose supervisor finished between progon's read of its state and its check of the pid is read again, never taken for lost. (progon-27)
- Fixed: a TERM (`docker stop` on a cancel or timeout) or INT stops the runner at once, also mid-step, mid-test, in the grant network lookup and in the `--since` git steps: every other process of the runner's process group gets TERM, then KILL after 3 s, before the stage is marked `stopped` and the fixtures are removed; the summary says the runner was stopped by a signal. `ready_timeout_seconds` bounds the whole readiness wait: each attempt (TERM, then KILL), the check that the fixture runs (a check cut short fails the stage, for a fixture without `ready` too), and no attempt begins after it; the fence's `progon-quiesce status` and the removal of fixtures are interruptible and bounded. (progon-27)
- Fixed: a profile's `env`/`netrc_env` and a `prepare` step's `$PROGON_ENV` cannot set the runner script's own variables (`R`, `P`, `W`, `HOSTNAME`, `PROGON_*`, `progon_*`), which redirected its records and the pids it signals; `$PROGON_ENV` cannot set the BuildKit variables of a `buildkit = true` run either. (progon-27)
- Fixed: `--since` mutates the last line of a new file without a final line break. (progon-27)
- Fixed: `scripts/build-pyz.sh` and `scripts/build-dist.sh` end on INT and TERM instead of finishing the build and ignore `CDPATH`; each builds into a temporary file or directory of its own beside the output and publishes it by renaming (the wheel and the sdist each by its own rename), the pyz once it ran, so an interrupted or parallel build leaves the output and other files alone. (progon-27)
- Docs: the runbook installs the client with `uv tool install progon` or `pipx install progon`, the pyz from a VM as the fallback; SECURITY.md states that a pyz client trusts the VMs it updates from. (progon-42)

### 0.6.26 - 2026-11-28

- Fixed: a runner that did not finish its script (killed in a stage it had begun, or between two stages, so without the end mark in `progon/phase.txt`) is an infrastructure failure (exit 2) naming the stage and the container exit, instead of a verdict from partial output (a shell run was green). (progon-25)
- Fixed: an OOM-killed container of the request (the runner, a fixture, one the tests started), also one only a read during the run saw, and a mutation run whose tool exited non-zero with mutants it never ran (mutmut killed mid-queue), are infrastructure failures (exit 2) with the cause, and keep their raw results, instead of green with mutants "not measured"; a failed initial test run stays a test failure (exit 1). A run with the broker whose diagnostics could not be read after the release is not green either. The server's `oom_killed_total` counts also containers whose records were dropped; from a server without it, dropped records only add a summary warning. (progon-32)
- Fixed: without `run.owner`/`PROGON_OWNER` and with no user name known (a container uid without a passwd entry), a run is refused with `cannot determine the run owner: set PROGON_OWNER or run.owner` (exit 64) instead of a traceback; other commands no longer need the owner. Without `HOME` either, a command that needs the default paths stops with `cannot determine the home directory ...` (exit 64). (progon-36)
- Fixed: an unexpected error in progon is one line and exit 2 (exit 1 is only a negative verdict of the run); `PROGON_TRACEBACK=1` prints the traceback. `progon list --limit` takes only a positive integer and `--cpu` only a finite number of at least 0.001 (exit 64 otherwise). (progon-36)
- Fixed: a run that would upload the configured `run.netrc_file` with the sources is refused with a configuration error (exit 64): as a snapshot file under any name (a hard link included), a kept state file, a changed file of `--since` or its base version in the patch (file names reach git as literal paths, never as pathspec patterns), the `--baseline-without` patch, or in the history of `git_history = true`. (progon-37)

### 0.6.25 - 2026-11-28

- The client is published on PyPI: `uv tool install progon` or `pipx install progon`. A package installation does not update itself from the VMs; upgrade it with the same tool (`uv tool upgrade progon`). (progon-42)

### 0.6.24 - 2026-11-28

Initial public release. Tag `client-v0.6.24`; speaks protocol 1.

- `progon <project> <kind>` runs a project's tests on shared test VMs from a declarative profile (`.progon/<project>.toml`) and prints a short summary; the exit code is the verdict. (progon-22)
- Adapters for Go, .NET, Python and JS/TS tests, a shell adapter (exit code, TAP or JUnit XML), and mutation through gomutants, Stryker.NET, StrykerJS and mutmut, with `--since` and `--split`. (progon-22)
- Live status, details on request (`progon show`), `progon check` before any VM is used, and self-update from the VMs. (progon-22)

## Server

### 0.26.1 - 2027-01-01

- Fixed: the `name` filter of `docker volume ls`, `docker network ls` and `docker ps` inside a run matches the names the run gave: `^name` and `^name$` find the object, and text of the grant's hidden prefix no longer matches. (progon-904)
- Fixed: an image step is no longer refused for disk on the reserves of grants that ended while the server measured images or removed build cache, and a refusal names what limited eviction (`eviction_limit`). (progon-902)
- Fixed: routine image-stage polls no longer wait for their heartbeat to reach disk, avoiding client timeouts during slow journal commits. (progon-901)

### 0.26.0 - 2026-12-30

- Fixed: image stages and classic builds report progress during long waits for image locks, and image-stage polls read the grant and image store without querying Docker. (progon-900)
- Fixed: a bare runner image ID missing from the selected VM fails preparation with the VM name and instructions for using a registry reference. (progon-897)
- Fixed: repeated slow Docker inventory cannot consume the archive upload's entire deadline before it reads stdin. (progon-898)
- Fixed: periodic garbage collection waits up to two minutes for a pass on the same root to finish and identifies the root if the lock is still busy. Scheduled recovery of finished grants' dangling image steps gives active classic builds time to finish while new classic builds wait to enter the shared cache. (progon-895)
- Fixed: deferred cleanup can untag a shared image within its time budget after a previous pass saved the same ancestry. (progon-867)
- Fixed: deferred image cleanup continues with independent tags if the daemon's shared image ancestry cannot be saved. (progon-866)
- Fixed: forced release and release of legacy grants signal in-flight source transfers before waiting for the grant lock. (progon-871)
- Fixed: authenticated release reserves the cleanup before signalling a transfer, so concurrent garbage collection cannot take over that release. (progon-878)
- Fixed: source asks fall back to archive uploads when a busy store delays operation setup or cleanup. (progon-877)
- Fixed: admission can finish a large source-store recount before taking its locks, so a missing estimate need not repeatedly block grants. (progon-875)
- Fixed: source-store cleanup preserves the pins of an ask that publishes its grant record as the asker exits. (progon-874)
- Fixed: slow Docker inventory leaves more of the eviction budget available to free disk space while preserving peer claims. (progon-873)
- Fixed: archive uploads recognize gzip when its header arrives in separate SSH reads. (progon-876)
- Fixed: a slow image-store scan no longer consumes the time allowed to verify folder backing against Docker. (progon-809)
- Fixed: OCI eviction preserves peer claim backing when the Docker image filesystem cannot be verified. (progon-808)
- Fixed: source transfers stop copying cached files when released or out of time, including on split storage. (progon-854)
- Fixed: authenticated release signals source transfers while they hold the grant lock. (progon-853)
- Fixed: source asks can return archive fallback while a busy source store defers cleanup of their unused pins. (progon-852)
- Fixed: image eviction gets a separate work budget after waiting for the eviction lock. (progon-851)
- Fixed: source transfers stop on release or deadline expiry while a connected peer pauses its input. (progon-850)
- Fixed: image eviction rechecks the free-space line when disk reservations change during a step. (progon-846)
- Fixed: source-store estimate recovery now shares the lock wait budget, keeping a long recount from delaying disk admission on other roots. (progon-841)
- When older and newer server roots share a Docker daemon, an older root can admit a grant during one image removal and leave its image step short of disk. To reduce the risk during heavy eviction, see [Upgrading server roots that share Docker](server/docs/install.md#7-upgrade). (progon-840)

### 0.25.0 - 2026-12-29

- Fixed: deferred image cleanup saves shared image ancestry before untagging so GC can recover it after an interruption. (progon-858)
- Fixed: slow Docker image eviction leaves the disk ledger available, and an upload stops evicting when its grant is released or its server deadline passes. (progon-838)
- Fixed: source transfers stop evicting on grant release or expiry of their server deadline. A busy source store no longer blocks the disk ledger while a source request tries to pin cached files. (progon-838)
- Fixed: admission that needs image backing checks the disk ledger after Docker measures that backing. Admission that fits in free space can proceed during image eviction. (progon-838)
- Fixed: release saves a shared image's ancestry before removing its local tag so an interrupted release can recover it. (progon-784)
- Fixed: image cleanup resumes after a completed peer tag scan leaves too little time for cleanup in the same GC turn. (progon-783)
- Fixed: a release retried after a file cleanup failure preserves shared descendants for later image cleanup. (progon-718)
- Fixed: legacy grant image recovery finds newly orphaned steps even while an unreadable candidate is waiting for retry. (progon-730)
- Fixed: image cleanup resumes large pending peer tag scans across GC turns so terminal grants in different roots can make progress. (progon-723)
- Added: GC identifies images whose descendant checks exhaust the cleanup budget. (progon-717)
- Fixed: the original grant can reclaim untagged build steps after a peer releases its direct hold on them. (progon-719)
- Fixed: release remembers a shared image after removing its tag even if the image cleanup turn ends immediately afterward. (progon-724)
- Fixed: image admission excludes folder backing when recorded key images have no verified Docker filesystem, and eviction identifies the directory problem. (progon-767)
- Fixed: image steps skip Docker filesystem discovery when the local inventory already backs all peer claims. (progon-764)
- Fixed: preparation records completed image evictions when a later Docker lookup fails, and source-room recovery uses the partial progress. (progon-763)
- Fixed: image eviction can skip a build-locked OCI root and remove the next eligible root without Docker discovery when local backing covers peer claims. (progon-762)
- Fixed: image preflight and watch retry backing measurements when the Docker image directory is missing or temporarily cannot be inspected. (progon-734)
- Fixed: image-store candidate selection can take an OCI root before Docker filesystem discovery when local data alone backs peer claims. Folder eviction needs a verified Docker image filesystem when it could otherwise skip a key image. (progon-731)
- Fixed: cleanup of stacked builds can finish across two roots even when one finished grant still has unrelated images awaiting removal. (progon-513)
- Fixed: interrupted grant image discovery rechecks names when a peer stops holding a stacked image. (progon-516)
- Fixed: periodic cleanup of derived BuildKit images proceeds using verified usage marks even when the daemon's image catalog is slow. (progon-701)
- Fixed: cleanup of older deferred image records preserves ancestry after it removes a shared descendant's local tag. (progon-517)
- Fixed: the original grant can reclaim a shared descendant that survives removal of its last peer tag. (progon-518)
- Fixed: resumed image cleanup rechecks tags and digests before touching their ancestors. (progon-467)
- Fixed: later GC passes can reclaim earlier steps of an unrecorded classic build as they become dangling. (progon-468)
- Fixed: legacy grant image recovery runs independently of image store housekeeping and reports results and skip reasons. (progon-713)
- Fixed: image steps keep verified image-store backing when Docker info fails or reaches the inventory deadline. (progon-704)
- Fixed: image eviction inventories only candidate data on the filesystem that needs space. (progon-703)
- Fixed: image steps keep completed backing measurements when the Docker images and stored folders are on different filesystems. (progon-680)
- Fixed: image steps keep a complete Docker disk-usage response at the backing inventory deadline when no folder scan remains. (progon-645)
- Fixed: neighbour image exports without a key record are evicted before recorded exports, including when a record is dated at the Unix epoch. (progon-674)
- Fixed: grant image cleanup and classic build cache eviction defer when the shared build lock is unavailable. (progon-601)
- Added: image GC reports otherwise eligible named pulls it retained because their tag timestamps could not prove ownership. (progon-631)
- Fixed: a registry refresh that keeps the image ID can add a proven manifest digest to its image GC ownership record. (progon-632)
- Fixed: reusing an owned BuildKit image restores its usage mark after interrupted preparation or a failed stamp write. (progon-633)
- Fixed: garbage collection distinguishes an unavailable classic build lock from a lock held by another build. (progon-655)
- Fixed: a registry refresh can preserve an owned image's tag timestamp proof when the daemon's image inventory is unavailable and its ID and proven names stay the same. (progon-656)

### 0.24.0 - 2026-12-28

- Fixed: image folder uploads reserve disk in windows shared across files, reducing Docker inventory calls on busy servers. (progon-590)
- Added: periodic age and disk-pressure eviction for Docker images the server can prove it owns, with an operator dry-run mode. (progon-22.5)
- Fixed: image steps keep a completed backing measurement when its final operation finishes after the local inventory deadline. (progon-597)
- Fixed: the mapped-port relay keeps opening other listeners when it cannot create or register one socket, and retries the failed listener on the next sync. (progon-619)

#### Upgrade notes

- Enable systemd user lingering for the server's SSH user so the GC timer can run after logout. The installer enables a timer per root. Set `image_gc_mode = "dry-run"` to report image candidates without removing them. (progon-22.5)

### 0.23.0 - 2026-12-28

- Fixed: the mapped-port relay caps each kernel accept backlog at 256 entries or the grant's relay connection limit, whichever is smaller. (progon-394)
- Added: `drain --no-wait` acknowledges a drain before garbage collection finishes. (progon-589)
- Fixed: image steps retry a transient inventory failure before requiring extra free space for peer reserves. (progon-575)
- Fixed: image steps with no source byte claim skip the Docker lookup used to verify that claim. (progon-578)
- Fixed: a waiting OCI copy checks the disk watch without holding the index lock the watch may need. (progon-579)
- Fixed: folder uploads avoid a duplicate image inventory before writing a file that fits. (progon-577)
- Fixed: history cleanup keeps a legacy grant when its unmarked base row may be in a missing retained month. (progon-580)
- Fixed: the first wait for the disk ledger retains its budget after admission queues for the root's state lock. (progon-576)
- Fixed: garbage collection retries failed grant image discovery and recovers abandoned classic builder label steps confirmed by retained grant history. (progon-596)

### 0.22.3 - 2026-12-26

- Fixed: history cleanup recognizes an expired initial grant row when a legacy mark omitted its month. (progon-553)
- Fixed: server stats omit invalid waits from stored grant records and keep the other measurements. (progon-545)
- Fixed: admission retries a briefly busy disk ledger, releasing the root's state lock between attempts. (progon-552)
- Fixed: image preflight and its disk watch preserve free space for other grants when their image claims lose evictable backing. (progon-551)
- Fixed: source uploads and image steps stop before writing when Docker cannot verify the disk ledger they need. (progon-550)

### 0.22.2 - 2026-12-25

- Fixed: garbage collection records complete preparation times for grants that finish cleanup during its pass. (progon-532)
- Fixed: admission returns a retryable capacity refusal when it cannot take the disk ledger lock within two seconds. (progon-529)
- Fixed: image preflight accounts for other grants' image claims in the eviction pool and requires free space for their remaining reserves. (progon-528)
- Fixed: a failed Docker binding check makes admission retryable and defers cleanup that needs peer image ownership. (progon-527)
- Fixed: an image folder upload reports a stop that occurs after receiving the folder and before accepting its transfer counts. (progon-525)
- Fixed: an image folder upload interrupted by grant cleanup reports that its grant closed, even after cleanup removed the stage record. (progon-524)
- Fixed: garbage collection recovers retained history rows in months omitted by older grant marks. (progon-533)
- Fixed: `stats` skips history lines with quota waits outside the range accepted by `report` and keeps valid measurements. (progon-536)

### 0.22.1 - 2026-12-25

- Fixed: a slow eviction inventory refresh after an image folder upload no longer expires the build session. (progon-567)
- Fixed: history reuses finalized preparation totals and stats reads static capacity without sampling active containers or workdirs. (progon-150)
- Fixed: stats counts parseable history rows with malformed fields as skipped and aggregates the remaining rows. (progon-147)
- Fixed: deferred history records use the grant's terminal month and keep outcomes reported after release on their own lines. (progon-146)
- Fixed: garbage collection keeps the grant record if retained history has lost its marked rows. (progon-145)
- Fixed: cleanup retries the tags and build steps below a stacked image after a peer root stops holding it. (progon-495)
- Fixed: a cleaned peer grant's preparation history no longer delays removing the last namespace tag. (progon-497)
- Fixed: stopping a builder image pull no longer waits for other processes to close the Docker CLI's output pipes. (progon-508)
- Fixed: interrupted image folder uploads report whether the session expired, the stage was cancelled or the grant closed. (progon-507)
- Fixed: stale attempt pointers no longer hide a later image build from waiting stages. (progon-506)
- Fixed: a stage waiting on an image build uses the ready image if a retry published it before the wait ended. (progon-505)
- Fixed: shell substitutions that BuildKit leaves to the shell no longer cause false Dockerfile heredoc errors. (progon-503)
- Fixed: disk admission counts the claimed part of another root's grant only once. (progon-216)
- Fixed: grant-driven image eviction keeps capacity for other grants' live image claims and checks the current disk threshold before evicting. (progon-217)
- Fixed: broker image loads credit only the archive blocks already written, including at the final spool check and when loading begins. (progon-218)
- Fixed: grants verify an image store's daemon binding before counting its capacity, writing disk reserves or evicting its contents. (progon-219)

### 0.22.0 - 2026-12-25

- Fixed: Dockerfile heredocs are recognized at shell word boundaries and use the full delimiter. (progon-193)
- Fixed: Dockerfile image references split by line continuations are classified and rewritten as one reference. (progon-179)
- Fixed: Dockerfile `COPY` and `ADD` are parsed consistently with the frontend for `--`, JSON arguments and inherited heredocs. (progon-185)
- Fixed: concurrent first binds leave a Docker daemon that loses the image store directory free to bind a different one. (progon-174)
- Fixed: the OCI index is persisted only after the directory entries for its image blobs are durable. (progon-175)
- Fixed: OCI archive indexes with malformed image digests are rejected before publication. (progon-176)
- Fixed: future-dated builder readiness records are ignored after a VM clock correction. (progon-177)
- Fixed: manifests with unsupported media types cannot leave the OCI index unreadable. (progon-178)
- Fixed: external images with a mismatched config or invalid build triggers are rejected before publishing the OCI root. (progon-180)
- Fixed: a registry outage for one build input no longer hides a missing image among other reachable inputs. (progon-181)
- Fixed: image folder uploads validate the entire gzip stream and count all transferred bytes before publication. (progon-182)
- Fixed: image folder writes that run out of disk or quota return a retryable refusal. (progon-183)
- Fixed: the registry check ignores manifest lists staged locally by the server user's Docker CLI. (progon-184)
- Fixed: registry answers distinguish a lone manifest from a one-entry or empty platform list. (progon-186)
- Fixed: pinned indexes select the baseline amd64 image even when Docker also has higher variants available. (progon-187)
- Fixed: malformed Docker image inspection and export data return a structured error. (progon-188)
- Fixed: differently named image folders can share the same content tree and upload. (progon-189)
- Fixed: image builds honor `Dockerfile.dockerignore` beside the Dockerfile. (progon-190)
- Fixed: the first image build on a fresh store can run without OCI inputs. (progon-191)
- Fixed: an image stage reuses a key published by another build while the stage was receiving its folder. (progon-192)
- Fixed: failed image imports roll back tags and records even when Docker applied a request before the reply was lost. (progon-194)
- Fixed: stopping an image stage interrupts builder image preparation and is checked before publishing the result. (progon-195)
- Fixed: image folder limits include cached trees with verified counts, and concurrent uploads share one grant budget. Older graphs gain counts on their next upload. (progon-196)
- Fixed: the image stage must finish before the grant can start its run. (progon-198)
- Fixed: the detached image stage executor can read its record immediately after startup. (progon-199)
- Fixed: failed image stages report the folders they finished and their elapsed time. (progon-206)
- Fixed: an image build waiter reads the failure of the attempt it observed when that outcome is still available. (progon-208)
- Fixed: image build waiters distinguish preparation logs from actual build steps when they time out. (progon-210)
- Fixed: image-stage credential refusals use a consistent response. (progon-213)
- Fixed: a late poll, replay, or upload cannot revive an expired image stage session. (progon-215)

#### Upgrade notes

- On upgrade, only images built from folders with a `Dockerfile.dockerignore` and the images that depend on them rebuild on first use. Unused images with old keys remain eligible for eviction. (progon-190)

### 0.21.2 - 2026-12-25

- Fixed: image cleanup deferred by a classic build rechecks peer ownership before removing tags or adopting images. (progon-485)
- Fixed: deferred cleanup of old builds resumes when peer ownership records become readable. (progon-486)
- Fixed: cleanup removes grant tags from peer-owned images once another reference can keep the image. (progon-487)
- Fixed: release limits image cleanup under the preparation and classic build locks and leaves remaining work for GC. (progon-488)

### 0.21.1 - 2026-12-24

- Fixed: the image stage rejects Dockerfile `RUN --network` and `--security` flags without `=value`. (progon-249)
- Fixed: releasing a grant defers Docker image removal while another classic build may be using the same daemon, preventing missing-image failures during concurrent builds. (progon-482)
- Fixed: broker image saves tolerate a paused reader for up to the archive stream's idle limit. (progon-474)
- Fixed: cancelling an image stage interrupts Docker archive transfers even when the response owns the socket. (progon-477)
- Fixed: cancelling an image stage interrupts Docker image checks while pinning an input or handing out the final image. (progon-478)
- Fixed: a slow image cleanup can no longer consume every GC pass ahead of other grants and the build cache. (progon-470)

### 0.21.0 - 2026-12-24

- Fixed: image disk estimates exclude keys under build, mismatched key records and OCI blobs held by live writers. (progon-220)
- Fixed: a builder bootstrap pull refused for disk ends the image stage with a retryable disk refusal. (progon-221)
- Fixed: image-stage grant events include disk evictions from context uploads and failed stages. (progon-222)
- Fixed: child images use the new export when a neighbour is rebuilt under the same key. (progon-224)
- Fixed: image stages protect the whole chain's resolved inputs before materialization can evict them, and cancel neighbour readiness checks when the stage stops. (progon-225)
- Fixed: image imports can reclaim disk space that ran short after the build finished. (progon-226)
- Fixed: runs waiting for an image build receive the leader's disk preflight refusal. (progon-227)
- Fixed: cancelling an image stage interrupts its disk eviction waits and daemon calls. (progon-228)
- Fixed: aborted OCI copies reclaim their unreachable blobs, deferring to collection if cancellation stops the cleanup lock wait. (progon-229)
- Fixed: garbage collection releases warm image keys before removing unrelated OCI roots. (progon-230)
- Fixed: image save uses the stream pool while waiting for Docker, stops on grant closure and retries a failed connection. (progon-231)
- Fixed: removing an image by id leaves its hidden server tag and removes the grant's own alias. (progon-232)
- Fixed: cleanup waits for an image stage even while that stage is pulling its builder. (progon-234)
- Fixed: closing a grant prevents a racing image-stage request from publishing a new stage. (progon-235)
- Fixed: garbage collection continues when the image-stage directory cannot be listed. (progon-236)
- Added: operators can set `docker_image_dir` to account for Docker images stored at a custom path. (progon-422)
- Fixed: legacy grant cleanup leaves untagged build steps recorded by other server roots. (progon-425)
- Fixed: cleanup of a grant's leftover images makes progress across GC passes when Docker is slow. (progon-428)
- Fixed: cleanup orders the tags of a grant's loaded base images after the builds that use them. (progon-429)
- Fixed: cache eviction leaves the ancestors of a cached image that someone has named. (progon-430)
- Fixed: admission can reclaim the build cache for inodes before creating the grant's files. (progon-431)
- Fixed: the broker can retry an interrupted setup under a restrictive umask. (progon-434)
- Fixed: runner work and volume directories get their required permissions even when the host umask masks owner access. (progon-436)
- Fixed: concurrent creation of the source store on its expected filesystem no longer makes a reservation fall back to archive transfer. (progon-459)

### 0.20.2 - 2026-12-24

- Fixed: wait-budget parsing reports the supported minimum for memory and disk. (progon-451)

### 0.20.1 - 2026-12-24

- Fixed: source store writes are refused when the server cannot check whether a grant without a disk reserve is open. (progon-406)
- Fixed: source operations release their pins even if their incoming files cannot be removed immediately. (progon-407)
- Fixed: changing the configured source store during a disk reservation or eviction no longer evicts files from the replacement store. (progon-408)
- Fixed: `source-put` leaves the source store's estimate alone if the disk ledger refuses its first write. (progon-409)
- Fixed: admission still accounts for readable source writes when another ledger directory is unreadable, and cleans up a grant whose reserve could not be published. (progon-411)
- Fixed: concurrent source store evictions settle each grant's claim only for the space its own eviction freed. (progon-412)
- Fixed: source store eviction checks for cancellation during scans and recounts, between filesystem calls and sorts. (progon-413)
- Fixed: source store garbage collection counts the top directory's allocated blocks in its size ceiling and in `bytes_held`. (progon-414)
- Fixed: the source store counts a file as evictable when cleanup removes the temporary link left by an interrupted upload fill. (progon-416)
- Fixed: a temporary I/O error checking the previous source tree no longer makes the server forget a replacement it could still recover. (progon-417)
- Fixed: a released grant's upload fill stops copying and cannot publish another file even if its tombstone could not be written. (progon-418)
- Fixed: a retried `source-put` can use space freed from the grant's source claim when its early writer reservation does not fit. (progon-419)
- Fixed: overlapping source write reservations keep enough disk space available for grants' full preparation budgets. (progon-287)

### 0.20.0 - 2026-12-22

- Fixed: source writer cleanup caps each polling sleep at the time left in its stop budget. (progon-312)
- Fixed: wait announcements require ASCII CPU numbers, report the correct option and TTL range in argument errors, and count only regular files toward the announcement limit. (progon-341)
- Fixed: `stats --week` reports unknown usage when missing history leaves a day without any coverage. (progon-330)
- Fixed: `stats --week` zero-pads early years and rejects a week that would extend past year 9999. (progon-329)
- Added: `stats --week` reports each ranked project's exact CPU-seconds alongside its rounded CPU-hours. (progon-324)
- Fixed: status marks grants overdue using the whole second it reports as its observation time. (progon-328)
- Fixed: the detached cleanup requested by status sees deadlines reached during host sampling, even when the image snapshot also needs refreshing. (progon-327)
- Fixed: wait announcements accept leading zeros in whole numbers and reject nonprintable run kinds. (progon-326)
- Fixed: long valid Unicode wait announcements are shown by status and retained until expiry. (progon-325)
- Fixed: broker startup preserves existing directory permissions and reports an unsafe path when the permissions prevent safe use by the broker or runner. (progon-359)
- Fixed: NuGet seeding makes private package directories instead of inheriting their permissions from the shared cache. (progon-358)
- Fixed: newly made private state and staging directories retain owner access even when the server's umask masks owner permission bits. (progon-357)

### 0.19.0 - 2026-12-22

#### Upgrade notes

- Upgrade every root on one Docker daemon to this release together (a second root on the same VM, such as a staging one, among them): `builds.lock` keeps a step another root's build reuses only from the roots that take it, so while one root still runs an earlier release, a removal of its build cache can still take a step from under another root's build (server/docs/install.md) (progon-369)

- Fixed: a project's Dockerfile can no longer pass a step of its own build off as another grant's: a `LABEL` (or `ONBUILD LABEL`) that writes out a key of the `progon.` namespace is refused with `invalid_build`, as the same label in `--label` was; a step that gets such a label through a variable or from its base image is kept in the root's build cache like any other step of the build (it was recorded nowhere and stayed on the VM), and the release of the grant it names leaves it alone. A Dockerfile longer than 4 MiB is refused. (progon-375)
- Fixed: a step short of disk is no longer refused because a `gc` pass holds the preparation flock at that moment: an image step and a `docker load` wait up to 5 s for it before they leave the build cache as it is, and a `gc` pass starts no removal of the build cache later than 2 s after it began. (progon-367)
- Fixed: a tag or an untagged image of a grant that Docker refused to remove at its release (another container used it) no longer stays on the VM for good: later `gc` passes try it again, unforced and children first, also after the grant's record is deleted for an untagged one. (progon-368)
- Fixed: with several roots on one Docker daemon, a root no longer removes a step of its build cache while a classic build of another root runs, which could be about to build on that step and failed with "No such image": builds hold the new `builds.lock` of the image store, and the removal waits for a later pass (`gc` answers `build_cache: {skipped: builds_running}`). (progon-369)
- Fixed: the root's build cache no longer goes by what a build's commands print: the images its stages ended with are taken from the daemon's own messages, the steps of a failed stage only while each is the parent of the next, a step that ran a container is never taken for a cache hit, and of the ONBUILD triggers a stage inherits the cache hits are told from the steps made; a `RUN` that printed the builder's lines could make the root record, and later remove, a step of another root, or leave its own unrecorded. (progon-370)
- `status` says which of its room is only an estimate, the new `room_provisional`: `["disk_mib"]` while the root's build cache could free more disk than its entries count. (progon-371)
- Fixed: a quiet `docker build` (`-q`) through the broker no longer leaves the stages beside its result on the VM: the daemon is asked for the full output, so the root's build cache records them, and the client still gets the image's id alone, without the "Successfully tagged" lines it got after it (of a failed build, the end of its output). (progon-372)
- Fixed: the release of a grant that ran a quiet `docker build` (`-q`) no longer lists the daemon's untagged images, which took from seconds to its timeout on a VM with thousands of images: its steps are known by their ids, as any other build's. The image of a `docker commit` that failed after the daemon made it is known by its id too. (progon-401)
- Fixed: a pull, build, commit or load that the Docker daemon fails with "no space left on device" is noted in `status` as `disk_refusal` (`image_pull_failed`, `image_build_failed`, `image_commit_failed` or `image_load_failed`, without a filesystem or numbers) and as a warning line in the host's log, as progon's own refusals for disk are; so is, at most once an hour, an `acquire` refused for disk alone while the root has no live grant (`acquire_disk_short`): no run's end will free that disk. (progon-373)
- Fixed: an `acquire` short of inodes on the root's filesystem gets the root's build cache there back before it is refused, as one short of disk does. (progon-376)
- Fixed: with Docker's containerd image store and the system's containerd on a mount of its own, the disk checks of image steps and the reclaim of the build cache look at the filesystem the images are on (`root` of `/etc/containerd/config.toml`, else `/var/lib/containerd`), no longer at `DockerRootDir`'s. (progon-377)
- Fixed: a cancelled or released image stage no longer goes on removing the root's build cache, holding the preparation flock, when it was short of disk at that moment: it stops after the removal under way. (progon-378)
- Fixed: an `acquire` short of a part of a MiB of disk no longer removes one image of the root's build cache more than it needs. (progon-379)
- Fixed: a record of the root's build cache that outgrew 64 MiB read as empty, and the next build replaced it with its own steps alone, so the images of all the others stayed on the VM: a build now makes room in a record that is nearly full, and never writes one longer than is read. (progon-374)
- Fixed: when a grant built one tagged image from another, its release takes the tag of the upper one first, and leaves the lower one when someone else named the upper: a daemon of the containerd image store removed the lower one from under it. (progon-400)
- Fixed: `acquire --repository` help and validation errors describe the actual character restrictions for repository names. (progon-317)

### 0.18.3 - 2026-12-22

- Fixed: `start` no longer runs on an empty `repo/` when a replacement of the sources was cut short and the previous tree is gone too: it is refused with `upload_required` (exit 4) until the sources are sent again. (progon-386)
- Fixed: a repeat `source-ask` answers `published` only while `repo/` is the tree its operation published; a grant whose `repo/` is another tree or gone (left so by an older server, or removed by hand) is asked for its sources again. (progon-387)
- Fixed: when the previous `repo/` cannot be put back after a replacement cut short (an input or output error), the command fails and the next one tries again; before, the replacement was forgotten and `start` could run on a tree the grant record does not name. (progon-391)
- Fixed: `gc` no longer makes a `lock` in a source store that holds anything else, and answers `foreign`, not `unavailable`, when its `lock` is a directory or a link. (progon-390)
- Fixed: an archive or a manifest with a symlink in place of a directory is refused with `unsafe_archive` (exit 2) and the entry's name, as one with a file there, not with `internal_error`. (progon-309)
- Fixed: a second `source-put` of an operation that another one is still receiving into is refused with `source_stale` (`details.reason: writing`); before, it replaced the first one's record in the disk ledger, whose write other grants then did not count. (progon-322)
- Fixed: a directory of the source store that `gc` removes, or another writer makes, while contents are received or copied is reserved in the disk ledger when it is made, and only then. (progon-331)
- Fixed: a `source-put` or a fill whose source store loses its mark, is replaced by another directory, or whose configured link is switched to another store while a content is read stops there: nothing, not even a `lock`, is made in the directory that took the store's place, and no write is reserved on another filesystem than the one it goes to. (progon-332)
- Fixed: `source-put` writes nothing into the source store before its first reservation in the disk ledger; it rewrote the record of its operation first, on a full disk or a ledger that does not read whole too. (progon-304)
- Fixed: the release of a grant ends the source store fill of an `upload` that is still running; before, a copy under way was stored after the release, its room no longer reserved. (progon-303)
- Fixed: a source store that cannot be written while an operation is ended no longer leaves the operation's `source-put` running and its partial tree on the grant's disk. (progon-302)
- Fixed: a `gc` pass counts the source store's estimate in the ceiling `source_store_max_bytes`, which it wrote only after the check; the blocks of the store's own top directory are still not counted. (progon-306)
- Fixed: `source-ask` and `source-put` refresh the grant's activation before they read their input, as `upload` does; a slow manifest that began in time could find its grant expired. (progon-301)
- Fixed: an open marker that cannot be looked at (an I/O error), or a writer recorded without its start time, no longer counts as gone: disk reservations and source store pins are kept, and a write into the source store is refused while the ledger is uncertain. (progon-288)
- Fixed: what an interrupted upload left of a content the source store already holds is no longer counted as evictable a second time, so admission does not count on room that is not there. (progon-289)
- Fixed: the first content the source store receives after its estimate was lost (an eviction on a full disk) is no longer counted as evictable twice. (progon-295)
- Fixed: a `source_store` path that is not there yet and lies in the root, its grants' directories or the image store is refused (`overlap`) before anything is made there. (progon-290)
- Fixed: a grant record whose `activation_deadline` is no text no longer fails every command that reads the source store's estimate; the pins of its operation are kept. (progon-291)
- Fixed: a content still being received or copied into the source store when its operation or grant ends is written no further; its remaining blocks took room on the disk until the whole of it was read. (progon-294)
- Fixed: `acquire` counts what a disk budget needs of the evictable space in bytes, not from the free space rounded down to a MiB: it could refuse a request `status` showed room for. (progon-292)
- Fixed: the activation time of a new grant counts from when it is made, not from before its `acquire` waited for the disk ledger and evicted. (progon-293)
- Fixed: `acquire` no longer grants room that a write into the source store took while the free space was measured. (progon-296)
- Fixed: a directory of the disk ledger that cannot be read no longer fails every `acquire`: a grant that fits the free space alone is made, and no evictable space is counted on. (progon-298)
- Fixed: an image stage that is cancelled while it waits for a lock to evict from the source store, or while it removes contents, ends the wait or the removals; a scan of the store already begun is finished first. (progon-297)
- Fixed: `upload` and `source-put` on a disk without free inodes go on evicting from the source store when the grant's claim cannot be written smaller; they failed after the first content. (progon-299)

### 0.18.2 - 2026-12-21

- Fixed: a release, expiry or `gc` on a VM whose daemon holds thousands of images no longer ends `cleanup_pending` with "docker image timed out after 30 s": the grant's untagged images are removed by the ids its job records name (a build records `grant_steps`, the images with the grant's label its walk met), without the listing filtered by the grant's label, which the containerd image store answers by reading every image of the daemon; a build without a complete record (a server before it, a quiet build, an output cut short, a walk the daemon did not answer; `grant_steps_complete: false` keeps the steps met) is walked down from its result and from the images of the grant's namespace tags, and its grant's untagged images listed as well and walked down from each, a failure of that listing recorded as an `image_list_failed` event instead of failing the cleanup; children go before their parents, what a kept image was built on stays, and an image Docker refused is tried again while a pass removes another. (progon-397)

### 0.18.1 - 2026-12-21

- Fixed: `gc` no longer removes a source store whose mark is valid but which holds anything else (a file or directory its layout does not name, or an entry of another type): it reads the whole layout under the store's lock before it removes anything, answers `source_store: {unusable: foreign}` and its pass touches nothing in it, `busy` and the estimate included (a grant that ends in the same `gc` still ends its own operations of the store, as its release does); an empty store is removed only when it holds nothing but its own files and empty subdirectories, read again just before. (progon-305)
- Fixed: sources that replace a published `repo/` no longer leave the grant record naming the previous tree: the replacement is written into the record before the first rename; when the work after the rename fails (the run directories, a step before the record) the previous tree is put back at once, and a process lost between the renames or before the record, or a record that could not be written, is settled by the grant's next command (`source-ask`, `source-put`, `upload`, `start`, the last also once more before it creates its container): the previous tree back as `repo/`, the publication of the source store that recorded its intent recorded, or the record's upload dropped when the previous tree is gone. A repeat `source-ask` no longer answers `published` for a tree that is not on the disk. (progon-300)
- Fixed: the mapped-port relay (`port_relay`) no longer resets every connection beyond 32 of a grant: one event loop serves all its connections, up to 1024 at once (fewer when the broker's limit of open files, which the broker now raises toward 8192 within the hard limit at its start, leaves less room); a connection over them waits for a slot at most 30 s instead of being closed, and gets it only while the grant still publishes its port; one that finds the 1024 waiting places taken, waits out its time or gets no socket for the published port is closed, logged and recorded as a broker refusal `relay_busy` with the number of connections in its details, at most one event every 5 s; the accept queue of each listener grows from 16 to 1024. The broker's stream relay waits on its sockets with `poll`, so descriptors above 1023 work. (progon-389)

### 0.18.0 - 2026-12-21

- Fixed: release, expiry and gc remove every untagged step of the grant's builds that carries its label `progon.grant`, also the step `LABEL progon.grant` the classic builder makes before `progon.owner` (it was never matched, and an `image_setup` or broker build left one untagged image per run on the VM), repeating the listing until no step of the grant is left; the steps under it stay as the daemon's layer cache. (progon-355)
- Fixed: the untagged steps a broker `docker build` or an `image_setup` build makes no longer stay on the VM for good: the root records the ones its builds made (`state/build-cache.json`), and removes them least recently used first, an image another image is built on, a container uses or someone named never: `gc` those unused for `build_cache_keep_seconds` (new `server.toml` key, default 604800, 7 days; its answer has `build_cache`), and a pull, build, commit, load or image step short of disk before anything else, with a grant event `build_cache_evicted`; later builds still reuse the steps meanwhile; `status` room counts the cache as an estimate, and an `acquire` that needs it gets it back first and is admitted only on the free space measured after that. Steps an earlier server left are not recorded and stay (`server/docs/install.md`). (progon-355)
- Added: `status` has `disk_refusal`: the root's last refusal for disk (`insufficient_disk`, `image_insufficient_disk`, `image_disk_full`, noted once what could be evicted went) with its moment, filesystem and numbers, for the VM's operator; each such refusal also writes one warning line to the host's log (`logger -t progon-server -p user.warning`) for an alert of its log collection, and `alert` says whether it was written (`logged`, `logger_missing`, `logger_failed`). An older client ignores the field. (progon-355)

### 0.17.1 - 2026-12-19

- Fixed: every directory the server makes on its state paths (the root's state, the image store, the source store, the NuGet caches; package trees copied into a grant's NuGet cache keep the modes they have in the shared cache) is made 0700 whatever the umask, and so is each missing directory above it: a disk reserve written before the first image build made the image store's directory with the default mode, writable by the group on a host with umask 0002, and the store then refused it for good (`image_store_unusable`). A store an earlier server left so stays refused until the operator runs `chmod 700 <image_store>`, once it holds only progon's files (`server/docs/install.md` §3). (progon-354)

### 0.17.0 - 2026-12-16

- `source-ask --publish`, named `source_publish` in `acquire`'s `features` beside `source_store`: the manifest may be followed by contents the client offers (the gzip tar of `source-put`), received as a put receives them, those the store holds read past; an operation that then lacks nothing is built and published within the ask, answered `published` with its `op`, the tree's counts and what it received, with the errors of `source-put`; otherwise `need` names what is still lacking, and the put that follows counts both. `archive` and an earlier `published` are answered as before. A client without the argument, and a server without the feature, work as before. (progon-347)

### 0.16.0 - 2026-12-16

- `status` shows the pool and names `pool_status` in `features`: `now` (the one moment the answer is counted on), `host` (load average, cores, memory and the root's filesystem from the sample of `room`, which now reads the filesystem with one `statvfs`) and `grants`, the live grants of every owner of the root (owner, project, repository, kind, state, `overdue`, request key hash, budget, moments, the run's timeout; never the task, token, spec or a path); a live grant past its deadline makes `status` start the detached gc pass, so an idle root is swept. (progon-311)
- `status` takes wait announcements and names `wait_announce` in `features`: a client waiting for quota announces its wait (`--wait-key-hash`, `--wait-project`, `--wait-kind`, the budget, `--wait-seconds`, `--wait-ttl` up to 300 s) or withdraws it (`--wait-withdraw`), and every answer shows the root's announcements of every owner as `waiting` with `waiting_incomplete`; they live in `state/waits/` (at most 1024 a root, metadata only), `acquire` withdraws the one of the grant it returns, `gc` sweeps the expired ones, and admission never reads them. (progon-311)
- `stats --week D` (named `stats_week` in `features`) answers the pool's week alone: for each of the 8 UTC days from `D` the CPU·h requested by every owner's grants and the distribution of the quota wait, the CPU·h of every project over the last 7 × 24 h without a cut, the static CPU capacity and the coverage of each window (`full`, `partial`, `none` with its reasons); no grant is listed. (progon-311)

### 0.15.2 - 2026-12-15

0.15.1 was tagged but never published: a test failed in its release run (the fix below). 0.15.2 ships everything listed under 0.15.1. (progon-321)

- Fixed: the test of what the writes of `source-ask` and `source-put` reserve expects the directory `objects/<2 hex>/` a put's new content makes, as 0.15.1 reserves it: it expected the reservation from before that change and failed (progon-321)

### 0.15.1 - 2026-12-15

- A write into the source store reads the records of the open grants only, not every grant the root keeps: a reservation took a read of each record of the root's history, so `source-put` took about 0.2 s per received file on a root with a few thousand grants. (progon-321)
- `source-put` reserves the files it receives a portion at a time (up to 64 MiB and 1024 inodes, never more than the rest it was asked for, a larger single file whole), as the fill of `upload` does, not one reservation with its fsynced record per file. (progon-321)
- `source-ask`, `source-put`, the build of the tree and the fill of `upload` resolve the source store's path once a pass, not once a file: the check resolves the root's places and took about 0.4 ms a file, 0.8 s of each command on a tree of 2000 files; each write still checks first that the store is the directory with its mark that the pass found. (progon-321)
- A write into the source store by `source-put` or the fill of `upload` reserves the directory `objects/<2 hex>/` it makes, not the file alone. (progon-321)

### 0.15.0 - 2026-12-15

- `acquire` takes `--repository R` (1..256 characters, no control character, line or paragraph separator): kept in the grant's record, shown with the caller's grants in `status`, a fact of the run history (only of a grant that has one), and no part of what a replay compares; `status` names the capabilities that need no config in `features`, as `hello` does, which now include `repository`. (progon-310)
- `stats` groups by repository: `repositories` of your confirmed grants in the short document (the 20 with the most grants), `verdicts_by_repository`, `expired_by_repository` and `usage.by_repository` in the full one, where each grant carries its `repository`. (progon-310)
- The run history's line limit for text fields within the protocol's limits is 3 KiB, as a grant line that carries the repository and an early outcome needs. (progon-310)

### 0.14.0 - 2026-12-15

- Added: the source store's way of sending sources, offered as the feature `source_store` (with `activation_seconds` in the answer of `acquire`) while a root enables the store, it is usable and the disk ledger reads whole: `source-ask` takes a manifest of the tree (gzip JSON) and answers the contents the store lacks (`need`), `none`, `published`, or `archive` with a reason; `source-put` takes those contents, builds the tree from the store by copy and publishes it as `repo/`; one operation per grant, ended by the next `source-ask`, `upload` or the cleanup; `uploaded.via` in `diagnostics`; the codes `source_store_disabled`, `source_store_unavailable`, `source_missing`, `source_mismatch`, `source_stale`; the event `source_store_unusable` (server/docs/protocol.md §3 "Source store operations") (progon-284)
- Added: on a root that enables the source store, `upload` copies every regular file the store lacks into it as it unpacks the archive (a content it holds is only used), before `repo/` is published, so the next run of the same tree sends only what changed; the copy is bounded in time (`max(2 s, 30 %)` of the unpacking, none after 600 s), and any refusal of the store stops only the fill, recorded as the grant event `source_store_skipped` (server/docs/protocol.md §3 "Source store operations") (progon-284)
- Added: every `gc` pass, on a root with the source store on or off, cleans the store by its `source_keep_seconds` and `source_store_max_bytes`: the leftovers of operations that are over, contents past their keep time, the least recently used unpinned contents above the ceiling, and an empty store unused for the keep time; the answer of `gc` has the key `source_store`, and `server/docs/install.md` has the operator's procedures (an idle VM, turning the store off, changing its path, a rollback) (progon-284)

### 0.13.0 - 2026-12-10

- Added: the image store, the state of project images shared by every root on a Docker daemon: the `server.toml` keys `image_store` (an absolute path, default `$HOME/.local/state/progon-image-store` of the server user) and `context_keep_seconds` (default 604800); the store is bound to the daemon by its `anchor.json` and a labelled volume `progon-image-store`, and another daemon's store, a second store for one daemon, another format or owner, or a directory others may write make it unusable (`image_store_unusable`, `image_store_conflict`); a key image is ready only when its record reads and names the image under its tag (server/docs/protocol.md §2) (progon-164)
- Added: `status` answers `image_build {state, reason, hint, evictable_mib, measured_at}`, whether the VM can build project images, read without Docker from the configuration, the subordinate id files and the image store's files; `acquire --image-build` checks again with the daemon and binds the image store, refuses with `image_builder_unavailable` (exit 10, `details{reason, hint}`) without making a grant, and names `image_build` in `features`; the error codes of a project image's stage (server/docs/protocol.md §3) (progon-164)
- Added: building project images needs Docker's containerd image store: `acquire --image-build` refuses a daemon with the classic store (`image_builder_unavailable`, reason `image_store_not_containerd`) without a grant or a binding, and records what it saw in the image store's `daemon.json`, from which `status` names the reason for 600 s after the acquire, so a VM switched to containerd comes back without an operator step; a binding conflict of the image store is checked before `daemon.json` is written, is refused as `image_store_conflict` and leaves the directory unchanged, even on a classic store (server/docs/protocol.md §3, server/docs/install.md §1) (progon-164)
- Added: the image store's one OCI layout `oci/` for the images a builder reads by digest: blobs written aside, checked and never overwritten, a root published in `index.json` only after all its blobs, under `oci.lock`; eviction removes only blobs no remaining root or living writer reaches; a dead writer's leftovers are removed by the next holder of the lock; the unique size of a root (server/docs/protocol.md §2) (progon-164)
- Added: `image-build`, the project image stage of a grant acquired with `--image-build`, before `start`: `--begin` records the stage and starts its executor (`image-stage`) in a session of its own, `--context` receives a folder the server lacks, `--poll` follows it (`current{folder, step, steps, mode, elapsed}`, the stage's log, its `outcome`; each call a heartbeat, 60 s without one stops it), `--log` reads a folder's full log (at most 16 MiB), `--cancel` stops it; a folder arrives as a gzip tar checked while it streams (128 MiB sent, 512 MiB unpacked, 10000 entries, only files and directories) with its canonical `tree`; its Dockerfile is parsed into stages and image references (`# syntax=`, `FROM`, `COPY --from`, `RUN --mount from=`, `progon.local/<name>`, ONBUILD triggers of a base unfolded) and refused as `image_build_invalid` with a rule and a line, `RUN --network=host` and `--security=insecure` in any spelling among them; external references are resolved to registry digests (a tag checked at most every `image_check_seconds`, `image_base_not_found`, `image_registry_unavailable`) and their bytes pulled by digest into `oci/`; the key is computed bottom-up along the chain of folders, and a final key whose image is ready is `present` at once (server/docs/protocol.md §3 "Image stage", §5) (progon-164)
- Added: a folder of an image stage is built by `buildctl` in a container of its own (`pg-<12>-imgbuild`: the derived BuildKit image as the runner, the building grant's cpu and memory, a network of its own, its inputs read-only, every registry denied by a source policy), its rawjson output the folder's log and step; a denied source or a refused Dockerfile is `image_build_invalid`, a failed step or another platform `image_build_failed`, a builder that does not start `image_builder_unavailable` recorded in `health.json`; the image is loaded under a temporary name and tagged `progon-image:<key>` with its keymeta and record only once its id is the digest of the archive's root manifest, and a failed or stopped build leaves nothing under the key (protocol §5 "Building a folder") (progon-164)
- Added: `start` of the final image of the grant's own image stage runs it with no ENTRYPOINT and HEALTHCHECK, each of its VOLUMEs a volume `pg-<12>-vol-<n>` of the grant or, under `/work`, a bind of the same directory of the work directory, so no volume hides the run's files; that image gone is `image_missing` with a hint to run again; any spelling of the project image repository `progon-image` as `image` is `invalid_spec` (reason `reserved`); other images start as before (protocol §3 `start`) (progon-164)
- Added: a stage image whose container cannot start for want of the command's executable (no `sh`) is `image_unusable` with `details{missing, hint}` and its container is removed; other start failures, and that one for any other image, keep their codes (protocol §3 `start`) (progon-164)
- Added: one build of a key at a time on a daemon, from any root: a stage that waits for the key gets its image (`waited`), or the failure of the attempt that ran meanwhile with its log (kept as `attempts/<key>/<a>/outcome.json`; a failure is not remembered), or builds the key itself when the builder left (cancel, a closed grant, a lost session, its time limit, a dead executor); a new attempt first removes every container of an earlier one and is written to `keys/<key>.attempt`, and only that attempt publishes; a waiter past its own limit ends at once with `image_build_timeout`, `mode: wait`, and the build so far, which goes on for the others; a grant whose open marker is gone stops its stage as closed (protocol §3, §5) (progon-164)
- Added: every image step evicts on the filesystem it writes up to its line and is refused with `image_insufficient_disk` and the numbers of that filesystem; a build, export or import below the line stops with `image_disk_full`; ordinary preparation steps evict on the root's filesystem before `insufficient_disk`, which now carries `evictable_bytes` (progon-164)
- Added: `gc` keeps the image store bounded: folders' content after `context_keep_seconds` unused, graphs and external image records after 90 days unused, a key's keymeta 90 days after its record, a build attempt once nothing reads it; `image_store` in its answer (progon-164)
- Added: an inventory of the feature's disk per daemon and filesystem (`inventory.json`) and its eviction: external images, then key images, then received folders, least recently used first, never what a live grant of any root uses, with estimated and measured bytes apart (progon-164)
- Added: every grant publishes its disk budget in the image store shared by the daemon's roots (`reserves/`, by filesystem), refreshed after each preparation step and removed at its cleanup; the image steps leave room for the other roots' live grants, the ordinary steps keep their threshold (progon-164)
- Changed: a broker `load` (`docker load`, `buildx --load`) is admitted by the ordinary disk threshold (the floor plus the grant's budget) before its body is read, evicting the image store's data on the root's filesystem when short, else `insufficient_disk` with nothing spooled; the spool keeps that threshold while the body arrives and stops with `insufficient_disk` below it, its partial archive removed; `load_too_large` is unchanged (protocol §6) (progon-164)
- Added: the disk room of `status` and `acquire` counts what the image store could evict on the root's filesystem (a snapshot at most 300 s old, less the live claims and the other roots' unused reserves there); a grant that fits only with it gets a claim of that part under `ledger.lock`, measured again there, or `insufficient_capacity` when two acquires would count on the same bytes; its own eviction settles the claim by the bytes freed as measured, its cleanup removes it; every image step and a claiming acquire write the snapshot (protocol §4) (progon-164)
- Added: a running image stage pins what its builds read in its `uses/` record (`inputs`) under `evict.lock` before relying on it, until the stage ends: each external base's digest (and a pinned index's linux/amd64 image), each neighbour's key image and its `oci/` root `key:<key>`; no eviction of any root takes a pinned input, so another grant's eviction or the stage's own later step can no longer remove a base or a neighbour image a build is about to read (protocol §2, §3, §4) (progon-164)
- Fixed: the roots `key:<key>` that exporting a neighbour adds to `oci/` no longer stay forever: they are eviction candidates on the image store's filesystem, taken first (least recently used by the key's `used_at`, a root whose key has no record before any other), and `gc` removes the root of a key that has no record any more, then sweeps the blobs no root and no living writer reaches and what dead writers left; a pinned root, the root of a key whose image is protected and the root of a key under build stay; `gc` counts the roots it removed (`image_store.removed.roots`) (protocol §2, §3, §4) (progon-164)
- Fixed: every writing phase of an image stage (materialization, a neighbour's export, the copy into `oci/`, a build, its import) first evicts to its line on the filesystem it writes and only then refuses with `image_insufficient_disk`, so a cold build below the line with evictable data builds instead of failing with `image_disk_full`; lock waits before that check stop only for a cancel, a closed grant, a lost session or the time limit; the copy into `oci/` keeps the line at each chunk and the image store is checked again before a root is published, and after an import both filesystems of the build; `image_disk_full` carries `details{fs, available_bytes, required_bytes}`, also to the stages waiting for that build (progon-164)
- Fixed: a VM left idle no longer refuses every run once its disk is full of evictable images: every `gc` pass (the one each `acquire` starts too) writes the image store's evictable snapshot anew after its lifecycle, and an `acquire` refused only for `disk_mib` while that snapshot is missing or older than 300 s measures the free and the evictable space again under `ledger.lock` and is admitted with a claim when they hold it, else refused with those numbers; `status` still asks Docker nothing (protocol §3, §4) (progon-164)
- Fixed: a client choosing VMs by `status` now reaches an idle VM whose room exists only through evictable images: a `status` that finds the image store's evictable snapshot missing or older than 300 s starts the detached `gc` pass as `acquire` does (one at a time) and answers at once without asking Docker, so the next `status` counts the evictable space (protocol §3, §4) (progon-164)
- Fixed: a stored external base that a stage resolves or reads again renews the time eviction dates it by (its manifest record, and for a pinned index the record of its linux/amd64 image), so a base in use is no longer evicted before an idle one; receiving a folder writes the evictable snapshot once instead of once per file (asking Docker once); a stage whose step frees disk reports `mode: evicting` on its folder while it does, then its mode before (protocol §3, §4) (progon-164)
- Added: the broker hides the repository of key images (`progon-image`) in every spelling Docker reads as it: inspect, create, save and history under it are `not_found`, a pull, build, commit, load, removal, tag or push under it is `reserved_name`; the run image an image stage made is the grant's by its id, with `progon-image` names left out of `RepoTags` and `RepoDigests`; `docker save` passes the daemon's archive on with the names of key images and of other grants left out of `manifest.json`, `index.json` and `repositories` (blobs and the image id unchanged), sent chunked so an archive cut short is an error to the client (protocol §6) (progon-164)
- Added: releasing or expiring a grant waits for its image stage's executor to end and keeps any from running until the cleanup is done (one still running after 30 s leaves `cleanup_pending`, cause `image_stage_running`), then removes the builder's container and network by label, the stage's records and the grant's `uses/`, `reserves/` and `claims/` lines, and leaves key images and their records; `gc` removes what of a stage is left after its grant's cleanup; install.md describes a rollback: removing the key images by `reference=progon-image` and the image store, or keeping them under the SSH trust model (protocol §3) (progon-164)
- Fixed: a broker `docker save` gets its last chunk only once the daemon's tar has ended with both end blocks and the daemon's answer has ended after them with nothing but zeros; an archive cut at a member's boundary, with one end block, a broken header or the daemon's error after it, is an incomplete body to the client instead of a whole archive without the rest of its images (protocol §6) (progon-164)
- Fixed: the broker applies a `docker images` `reference` filter itself, by Docker's rules, to the names the list shows, and never passes it to the daemon, so a filter on a key image's hidden `progon-image` name no longer tells whether a visible image has it; a malformed pattern is `invalid_filters` (protocol §6) (progon-164)
- Fixed: the repository of key images is recognised whatever the case of its registry host (`DOCKER.IO/library/progon-image:<t>`, `INDEX.DOCKER.IO/library/progon-image:<t>`), by the broker on every channel and by `start` (protocol §3 `start`, §6) (progon-164)

#### Upgrade notes

- The ordinary preparation steps (a pull of `image`, `image_setup`, a commit, a broker load) that are short of disk now first evict the image store's data on the root's filesystem, key images among them when Docker's data root is on that filesystem, and only then refuse with `insufficient_disk` (server/docs/install.md §1, protocol §4 "Eviction") (progon-164)
- Every root of progon-server on one Docker daemon must run as one user and name one `image_store` (the default is the same for the roots of one user): the store holds the disk reserves of all their grants; a second store for one daemon leaves the VM unable to build project images (`image_store_conflict`) (server/docs/install.md §3) (progon-164)
- A root of an older server on the same Docker daemon publishes no disk reserve in the image store, so the image steps of the newer roots leave no room for that root's grants (server/docs/protocol.md §4 "Disk reserves") (progon-164)
- Project images need a VM set up for them: `buildkit_image`, a non-root runner with subordinate ids, unprivileged user namespaces and Docker's containerd image store; `progon-server status` names what is missing in `image_build` (server/docs/install.md §1) (progon-164)
- A rollback to an older server leaves the key images `progon-image:<key>` and the image store on the VM: server/docs/install.md "Rollback" says how to remove them or what keeping them means (progon-164)

### 0.12.1 - 2026-12-08

- Fixed: the server's test suite runs again with `python3 -m unittest discover -s tests -t .` from `server/`, as CI runs it: the stats tests imported their helpers by a path only progon's own runner resolved. The server itself is the same as 0.12.0, which was tagged but not released because its CI failed on this (progon-136)

### 0.12.0 - 2026-12-08

- Added: a run history of the root, `state/history/` (monthly JSON Lines files and `meta.json`, enabled by the first command that reads `server.toml`, the closing `status` of `install.sh` on a new or updated root), and the `server.toml` key `history_months` (default 6) for how long its months are kept (server/docs/protocol.md §2) (progon-136)
- Added: the end of a grant writes its facts to the run history (`grant` and `update` lines: owner, project, run kind, request, its moments, how it ended, exit code, OOM, pending cleanup, broker refusals, image preparation seconds); release, cleanup and `diagnostics` try the history lock once and never wait for it or fail through it, and an expired grant records whether it outlived its activation window or its lease (server/docs/protocol.md §2) (progon-136)
- Added: `gc` writes the history lines a finished grant still lacks, deletes a record past `retention_days` only once its facts are in the history and fsynced (otherwise it stays, named in the new `history.errors` of the gc answer), and removes the history's months past `history_months` (`history.removed_months`); it never waits for the history lock, so a held one leaves that work to the next pass; `pending` and `drain --status` are unchanged (server/docs/protocol.md §3) (progon-136)
- Added: every `acquire` refused for a new grant (`insufficient_capacity` of any kind, `draining`) writes a `refusal` line to the run history, after the global lock and without waiting for the history lock; its answer is unchanged, and a line the history cannot take is lost silently (server/docs/protocol.md §2, §3) (progon-136)
- Added: the command `report` (feature `report`): a client's outcome of a grant's run (verdict, seconds waited for quota, the owner's base, optional test counters) into the grant's record and its run history lines; `report` and `stats` take and ignore arguments they do not know (server/docs/protocol.md §2, §3) (progon-136)
- Added: the command `stats` (feature `stats`): what a root did in a window from its grant records and run history, read without a lock; the short document holds aggregates of the pool and yours, `--full` the grants and aggregates by name; an unreadable grant record is `state_corrupt` (server/docs/protocol.md §3, SECURITY.md) (progon-136)

### 0.11.2 - 2026-12-07

- Fixed: `stop` answers `stopped: false` when the run container ended before the Docker daemon handled the stop (the server now stops it through the Engine API, whose 304 says it was already stopped; `docker stop` reports that as a success), so the client reports such a run's own end, not a stall's `TIMEOUT` (server/docs/protocol.md §3) (progon-129)

### 0.11.1 - 2026-12-07

- Fixed: the run container's `/etc/passwd` and `/etc/group` get an entry of the runner's uid and gid where the image has none (added in the container's own layer before it starts, each file keeping its mode and owner; the image is not changed; a copy that fails and cannot be undone fails `start` with `docker_error`, and the next `start` makes the container again from the image, rather than start a run with a damaged `/etc/passwd`), so a tool that asks who the user is (Node's `os.userInfo()`, getpwuid) no longer fails with `ENOENT` on a VM whose runner uid is not one the image knows (server/docs/protocol.md §3) (progon-128)
- Fixed: the run container is created with SIGTERM as its stop signal, so `stop` (a cancel, the run's timeout, a stall) reaches the runner's trap and its last collection also with an image whose `STOPSIGNAL` is another signal (progon-122)

### 0.11.0 - 2026-12-05

- Added: `run_network_ipv6` in `server.toml` (default false): grant networks are created with `--ipv6` (a ULA subnet of the daemon's, NAT66 egress) on a host with an IPv6 default route, the run container gets `PROGON_NETWORK_IPV6=1`, and `acquire` names the feature `network_ipv6`; on a host without the route the key changes nothing and `status` answers `network_ipv6: "unavailable"` (server/docs/install.md §3) (progon-69)
- Changed: the run container is created through the Engine API on `/var/run/docker.sock` (the request the docker CLI makes of the same options, at the daemon's own API version) instead of `docker create --env K=V ...`, so the run's environment, which may hold secrets, is on no command line other users of the VM can read; a socket it cannot reach fails `start` with `docker_unavailable`; a daemon's refusal names its HTTP status only (server/docs/install.md) (progon-45)
- Added: credentialed commands take `--token-stdin`: the grant token is the first line of stdin, the command's own input follows it, so it is not on a command line other users of the VM can read; `acquire` names `token_stdin` in `features`, and `hello` names the features that need no config (`export_paths`, `token_stdin`); `--token` works as before (protocol 1, additive) (progon-45)
- Changed: an image preparation job left `unknown` (a pull stopped past its 900-s deadline whose tag may have moved) no longer blocks image preparation on the VM until an operator runs `preparation-clear`: once its pull process is gone and 900 s have passed since it became unknown, the next preparation ends it as `failed` with reason `unknown_expired` and a `preparation_unknown_expired` event in its grant's log (server/docs/protocol.md §5) (progon-45)
- Changed: `acquire` no longer runs the gc pass itself: it starts `gc --detached` in the background, one at a time (`state/gc.lock`), and goes on to admission at once, so a stuck cleanup of another grant (a broker stop, `docker rm`, the reclaim helper and its image pull) no longer delays every new grant on the VM; what that pass frees is admitted by a later `acquire`; `gc` and `drain --status` run the pass as before (server/docs/protocol.md §3) (progon-45)
- Changed: the marker of declared exports names, as `skipped` with a path ending in `/`, a place below which a pattern could match that the walk did not enter: a link standing where such a directory could be (never followed; one entry, counted once, also for the patterns that match the link itself) and a directory it could not open, and says so with `format: 2`; a link there was left out before, so the files below it went missing without a word (server/docs/protocol.md §3) (progon-83)

#### Upgrade notes

- `run_network_ipv6` is off until set: turn it on only on a VM whose IPv6 egress from a Docker network you checked (install.md §3); `status` then answers `network_ipv6: "on"` (progon-69)
- The run container is created through `/var/run/docker.sock` directly: a host whose `docker` CLI reaches the daemon only through `DOCKER_HOST` or a docker context elsewhere fails `start` with `docker_unavailable` (rootless Docker was never supported) (progon-45)
- An `unknown` preparation job now ends by itself (`unknown_expired`) about 15 minutes after its pull was stopped; `preparation-clear` still ends it at once, and a job left `unknown` by an earlier server is timed from its record's last write (progon-45)
- `acquire` starts `python3 <root>/bin/progon-server.pyz gc --detached` as a background process of the SSH user; an expired grant's resources are freed seconds after an `acquire` instead of within it, so the first `acquire` after a grant expired may wait for capacity once more (the client waits for quota as usual) (progon-45)

### 0.10.0 - 2026-12-04

- Changed: admission counts a running grant past its 60-s startup window with at least `cpu × cpu_floor` of its granted CPU (max of measured use and the floor), so long runs in a quiet phase let in fewer grants: below 1 the cores can still be overcommitted by up to `cpu × (1 − cpu_floor)` per such grant once all are busy, 1 rules that out; a grant whose run exited keeps no floor past the startup window; `cpu_floor` is a new `server.toml` key from 0 to 1, default 0.5, 0 disables the floor past the startup window; finding the grants' cgroups takes at most 10 s per `status` or `acquire` (progon-108)

#### Upgrade notes

- Admission now counts a running grant past its startup window with at least half of its granted CPU (`cpu_floor = 0.5` by default), so a VM admits fewer long runs at once than 0.9.0 did; `cpu_floor = 0` in `server.toml` disables the floor (server/docs/install.md) (progon-108)

### 0.9.0 - 2026-12-03

- Fixed: a `broker_refusal` diagnostics event keeps the refusal's `details` (e.g. `budget_exceeded` with `used_cpu`, `used_memory_bytes`, `requested_cpu`, `requested_memory_bytes`, `limit_cpu`, `limit_memory_bytes`), which only the Docker client got before; kept while their compact JSON is at most 1000 characters (protocol 1, additive) (progon-105)

### 0.8.0 - 2026-12-01

- Added: the runner spec takes `export_paths`, 0..64 patterns of files under the run's `repo/` (`*`, `?`, `**`; no absolute path, no `..`), checked at `start` (`invalid_spec` with `field` and `index`) and part of the spec's fingerprint; `acquire` answers `features: ["export_paths"]`, fresh and on a replay, so a client knows before `start` whether the server takes the key (protocol 1, additive) (progon-95)
- Added: `results` of a run started with `export_paths` also carries the matching files of `repo/` under `.progon-export/repo/` and, last, `.progon-export/export.json` (patterns matched, files exported, what was skipped and why, files that changed while read, the limit reached, a failed step); the server walks `repo/` with descriptors and `O_NOFOLLOW`, never takes a symlink, a hard link or a `.netrc`, copies through `state/uploads/<gid>/`, and stops at 500 000 entries, 100 000 files or 256 MiB; a failed export leaves `results/` whole, and without the key the archive is as before (progon-95)

### 0.7.3 - 2026-11-30

- Fixed: `docker rmi <id>` through the broker (the id in full, with or without `sha256:`, or a prefix of at least 4) of an image the run built, committed or loaded removes it as Docker does, answering `Untagged` for the name the run gave it and `Deleted` when the image is gone; it was refused as `shared_image`, and with `broker_refusal = "fail"` that stopped the run. Like Docker unforced, an image the run sees under several names, or one a container uses, is Docker's 409 conflict and stays; the daemon removes only the grant's own tags, never an image by its id, so nothing another grant or the VM's cache names goes with it; an id of an image that is not the grant's stays refused, as does `force`. (progon-84)
- Fixed: `docker rmi <name>` of a name the run gave its image, refused by Docker because a container uses the image, lost the name: the broker dropped it before the daemon answered and then failed the request. The name now goes only once the daemon removed the image's tag, and only the binding the removal read: a build that gives the name again meanwhile keeps it, and a removed name no longer comes back on an image an earlier build gave it. The conflict is Docker's 409, under the run's name. (progon-84)
- Fixed: nothing of another grant reaches the run through an image both made (the same id): its tags and digest references (`pg-<12 of its id>/...`) are left out of `docker image ls` and inspect, a reference in its namespace is `not_found`, and a removal Docker refuses because another grant's container uses the image answers a conflict without that container's id or the grant-local tag. (progon-84)
- Fixed: a container the run creates through the broker shows its image as the create named it (a tag, `tag@digest`, a digest, an id), as Docker does: `Image` in `docker ps` / `GET /containers/json` and `Config.Image` in inspect were the image's id, so a tool comparing them with the image it asked for recreated the container on every pass. The reference is kept in the grant record, not in a label; the container still runs the image the broker checked, by its id (`ImageID`). (progon-86)

### 0.7.2 - 2026-11-29

- Fixed: a run's client that closed its socket before the broker's answer (a test harness tearing down) got the broker to record a `broker_refusal` 503 "Request not completed (BrokenPipeError)", which `broker_refusal = "fail"` ended the run with; it is now a `broker_client_gone` event, no refusal, as is a request the client left unfinished, unless the daemon had failed the request (500 or above: that stays a `docker_api_error` refusal). A build whose client goes away goes on to its end. A failed connection to the Docker daemon is refused 503 with `details.side = "daemon"`: a `GET` or `HEAD` whose connection could not be made is tried once more, a request that may have reached the daemon is never sent again, and a relayed request the daemon closes without an answer is refused instead of ending in silence. (progon-80)

### 0.7.1 - 2026-11-29

- Fixed: an upload whose links lead out of the sources through one another (each inside by its text) is refused, `unsafe_archive`, and not published: every link of the tree is resolved through the others before it is (progon-67)

### 0.7.0 - 2026-11-29

- Added: a floating image tag (`rust:latest`, any reference without a digest) is checked with its registry at most every `image_check_seconds` (a new optional `server.toml` key, default 3600, 0 on every `image`) and pulled again when the registry has a newer image; a reference pinned by digest is never checked; the `image` reply names `repo_digest`, `checked_at`, `refreshed` and `check_failed` (the registry could not be asked: the VM's image is used, and said so); with `--setup` the runner image is built from the pulled image by its id; before, an image in the daemon was never pulled again and runs went on an outdated image (progon-66)
- Added: `release --grant ID --force --reason TEXT`: the operator releases a grant without its token; the grant's events keep `operator_release` with the reason; idempotent; other combinations of `--token`, `--force` and `--reason` are refused with `invalid_arguments` (progon-63)
- Fixed: an HTTP/2 (h2c) connection on the broker's socket, which Docker Compose 5.8 opens for the engine's jobs API (gRPC) when a stack goes down, was refused as a malformed request line, a `broker_refusal` that `broker_refusal = "fail"` ended a passed run with; the broker now answers each such connection's gRPC request UNIMPLEMENTED, as an engine without that service, never relays it to the daemon, and records a `broker_http2` event, which is no refusal and is not in `refusal_digest`; one per grant while it is kept, and reading such a connection is bounded in time and bytes, so it never holds a slot of short requests long. A grant's kept events keep its first broker refusal a client counts, so no later events push it out of `diagnostics` and `broker_refusal = "fail"` sees it. A malformed request line is named in its refusal by its first 64 characters, escaped. (progon-76)
- Fixed: of a grant's pulls, builds, commits and loads the later one wins (the image a pulled tag gives a container, a tag's alias), also when two of them end within the same second: their records have a sequence number of the VM, given under the preparation lock, and are no longer told apart by whole-second times and their random ids; a record of an earlier server, without one, comes first. (progon-78)

### 0.6.0 - 2026-11-29

- Added: `drain --owner TOKEN`: a drain with an owner is taken over (`drain`) or lifted (`undrain`) only by the same owner, checked under the global lock (else `drain_owned`, exit 4, and the drain stays); `undrain --force` lifts any drain; `drain --status` shows `owner` and, per grant, `lease_remaining_seconds` by the VM's clock, rounded up; `undrain` answers the `owner` it lifted; clients' `status` does not show the owner (progon-51)
- Changed: `scripts/rollout.sh` prints the grants it waits for on the first `drain --status` poll and again only when their set changes (a grant id or a state), not on every poll (progon-49)
- Changed: `scripts/rollout.sh` drains with an owner token of its own (`drain --owner`) and lifts only that drain (`undrain --owner`): past `--wait` it lifts it, skips the VM and goes on (exit 1 at the end); INT or TERM while it waits lifts it and ends the walk (neither a second signal nor Ctrl+C to the process group cuts the undrain short); INT or TERM during the install lets it end and stops with the VM drained and the token printed; a VM with a running lease longer than `--wait` by the VM's clock is skipped before it is drained; an empty answer counts only when its ssh ended within `--wait` (with `--wait 0`, the first answer after the drain), and no poll is made in the last second of `--wait`; a signal after the install stops before the next check; a drain request without an answer names the token to look for; a drained VM stops the walk before anything changes unless `--resume TOKEN` names the walk that drained it; a failure before the drain prints no undrain command; `--wait` and `--poll` are read as decimal (`010` was octal 8, `08` an error); needs a server with drain owners (progon-51)

#### Upgrade notes

- `scripts/rollout.sh` of this release drains with an owner token, which servers older than 0.6.0 do not know: it stops before changing anything on such a VM. Update a pool to 0.6.0 once with `install.sh`, one VM at a time and only while `drain --status` shows no grant, or with the `rollout.sh` of an earlier release; from then on use this one.
- While a walk runs, do not lift its drain with `undrain --force` and do not start a second `rollout.sh --resume` with the same token: a VM opened during `install.sh` may take a new grant while its files are replaced.

### 0.5.9 - 2026-11-29

- Fixed: inspect of a container with a bind below the workdir (made through `HostConfig.Mounts` or `Binds`) gave `"ReadOnly": null` in `HostConfig.Mounts` for a writable bind, which strict clients refuse (Docker.DotNet `InspectContainerAsync`: `JsonException` at `$.HostConfig.Mounts[0].ReadOnly`); the field is now left out when false and `true` when read-only, as Docker encodes it, and a mount point's `RW` is always a bool (progon-57)

### 0.5.8 - 2026-11-28

- Fixed: a full disk no longer stops cleanup: a grant record that cannot be written does not stop a release, an expiry or gc, which remove the grant's containers, images and workdir all the same and retry the record later (a release answers `cleanup_pending`, cause `state_write_failed`); gc takes each grant on its own, so an unreadable record or an unexpected failure of one grant lands in `pending` instead of failing every `acquire` on the VM with `internal_error`; the workdir, the reclaim helper and an interrupted upload are walked without recursion, one directory open at a time, so a tree of any depth is removed; the workdir marker goes last, so a removal stopped half way goes on. A grant's lock files are made with the grant, and a cleanup locks only its `state/grants/<gid>.cleanup`, never anything a run can reach (a run holding a lock on its workdir held the release off), so a full disk no longer keeps the first cleanup of a grant from starting; a cleanup removes the grant's new `state/grants/<gid>.open` marker first, which needs no room, so the grant stays closed to image preparation and gc finishes a release whose start could not be recorded without waiting for the deadline; a live grant of an older server gets that marker at the first gc pass while the disk has room. An unreadable grant record (an I/O error, broken JSON, or a record without the fields every command needs) refuses `acquire` and `status` with `state_corrupt` naming the file, instead of `internal_error`. A `start` or `upload` that comes while a release or expiry of its grant runs is refused (`cleanup_pending`) instead of making a container that cleanup would leave behind; a BuildKit start makes its volume and container under the grant lock, checking the grant is open in the same step, and removes what a failed start made; gc cleans a finished grant that Docker objects labelled for it still name, and while Docker does not answer that inventory it deletes no record and reports the grants `pending`, so `drain --status` is not `empty`. An image preparation whose process is gone no longer holds a full-disk cleanup off. A failed `acquire` removes what it made before its record. The workdir marker is read without blocking and only as a regular file, so a FIFO there no longer hangs a cleanup, `acquire` or `drain --status`. Measuring a live workdir, exporting `results` and removing an upload's staging tree walk any depth too. (progon-23)
- Fixed: a cleanup removes only the grant's own references, its namespace tags, and never a tagged image by id (`docker image rm --force` took tags and digest references that were not the grant's); an untagged image of its builds that carries both of the grant's labels is removed by id, unforced, only when an inspect right before shows neither a tag nor a digest reference; every removal passes `--no-prune`, so an untagged parent image that may be another's stays. A workdir that a cleanup emptied but could not remove is removed by the next one, marker or not. (progon-23)
- Security: packages a run restored into its `nuget_cache` are no longer copied into the VM's shared NuGet cache at release: the run writes the `.nupkg` and its `.sha512` itself, so a planted package reached every later run; the shared cache is filled by the operator only, and read only once it holds the operator's mark `.progon-cache-version` (install.md §3); a cache an older server used must be emptied or refilled from trusted feeds before the mark is written (install.md §7). (progon-26)
- Fixed: the grant-record lock is held per thread: two threads of a broker no longer write one grant without the lock, which could lose a core update (`closing`, `state`, `cleanup_pending`) or a recorded refusal. (progon-26)
- Added: `docker image save --platform linux/amd64` through the broker (API v1.48, the `platform` query); the save goes to the daemon at v1.48 when the caller's version is older, a daemon older than Docker Engine 28.0 refuses it with `docker_engine_too_old`, another platform is `unsupported_image_platform`. (progon-43)
- Added: `scripts/rollout.sh` updates a pool of VMs one at a time: drain, wait until no grant is left (naming the grants it waits for, bounded by `--wait`), `install.sh`, check `hello` and `status`, undrain; on a failure it stops and leaves that VM drained. Before the first drain it checks that both pyz start (the server's `hello`, the client's `version`) and that `install.sh` is next to it, which it runs through `sh`, so files downloaded without the executable bit work. It takes an IPv6 host in brackets like `install.sh`. It checks before the install and before the undrain that its own drain still holds, and no sleep goes past `--wait`. It waits only for grants whose run is under way or may still start (`running`, `offered`), not for finished ones (`exited` with results not fetched). It ships with the server release files. (progon-44)
- Fixed: `install.sh` checks that both pyz start and `server.toml` with the server it installs before copying anything, and removes its temporary files on the VM after a failure or an interrupt (their names are unique across machines, and those it cannot remove are named). A running command or broker loads every module of its pyz, and the build transport it installs, at start, so an install that renames a new pyz over it no longer breaks its later imports (`bad local file header`). (progon-27)
- Fixed: the broker checks the Σ caps of a create or start and runs it under one lock, so parallel creates (`docker compose up`), a create and a build reserving its caps, or a create while a container restarts, can no longer exceed the grant together; it reads one request body above 2 MiB at a time, a second one waiting in a queue of its own so short requests and streams keep their pools (`broker_busy`, pool `large_body` after 900 s, `large_body_wait` when the queue is full); a save's `platform` reaches the daemon as the broker's canonical JSON; an image removal of the run reaches the daemon with `noprune=1`, so an untagged parent that may be another's stays; its socket is mode 0660 instead of 0666. (progon-27)
- Fixed: a netrc is readable by a runner with another uid (mode 0640, the shared group); `results` creates the run's directories through descriptors, so a directory the run swaps for a symlink no longer makes the server change the mode of a path elsewhere, and does not open the ones that exist (an unreadable `repo/` does not stop it); `live --max-bytes 0` before `runner.log` exists answers an empty tail instead of `internal_error`. (progon-27)

### 0.5.7 - 2026-11-28

- Security: a bind below the workdir is sent to the daemon as a subpath of a hidden bind-type volume of `repo/` or `results/`, which the daemon resolves inside that directory at every start; with the broker the run container now has `repo/` and `results/` as mount points of their own, so the run cannot replace them (`rename(2)` and `link(2)` between them fail with EXDEV: `ln` fails, `mv` copies), the broker refuses such binds without them (`binds_unavailable`), and an `upload` is refused once the run container exists, even after an interrupted start, instead of replacing the mounted sources; an upload is unpacked under `state/uploads/<gid>/`, never inside the workdir a run container mounts. A run could replace a directory with a symlink after `docker create` and have the next start mount a host path, up to `/`. The image's files are not copied into a bound directory (`NoCopy`). A bind below `repo/` or `results/` needs Docker Engine 26.0 or newer; an older daemon refuses it with `docker_engine_too_old`. (progon-24)
- Fixed: a container's `--cap-drop` is applied: it gets the base set (`CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETGID`, `SETUID`) minus what it drops (`--cap-drop ALL`: none), plus `SYS_PTRACE`, and for a root container `SYS_CHROOT`, when asked. `HostConfig.CapAdd` holds only what was asked for: the base set is what remains of Docker's default set after the broker's `CapDrop`. A `--cap-drop` naming no Linux capability is refused (`unsafe_hostconfig`). dockerd must hold all of Docker's default capabilities (a rootful dockerd does unless its service limits them). (progon-39)
- Added: `diagnostics` answers `oom_killed_total`, the number of the grant's containers that were OOM-killed (each once, never going down when old container records are dropped or a container is removed), and `last_oom_container`, the name of the last one (protocol 1, additive). While the broker runs it counts them from the daemon's `oom` events, from the daemon's clock at its start and once more up to the release, so a container removed by the daemon itself (`docker run --rm`) is counted too. (progon-32)

### 0.5.6 - 2026-11-28

Initial public release. Tag `server-v0.5.6`; protocol 1.

- A one-shot command over SSH: grants with CPU, memory and disk quotas, admission, uploads, runs in a hardened container, results and cleanup. (progon-22)
- A per-grant Docker broker for fixtures, `docker compose` and builds inside a run, image preparation with a disk floor, and draining a VM for maintenance. (progon-22)
- `scripts/install.sh` installs it with the client it serves. (progon-22)
