---------------------------- MODULE DispatchRecovery ----------------------------
(***************************************************************************)
(* One stage call through src/foreman/dispatch.py, with the attempt        *)
(* journal of src/foreman/worker.py (AttemptJournal). Foreman may crash    *)
(* between any two steps. A crash loses the process and keeps the following:  *)
(* the LangGraph checkpoint (committed once per node, durability "sync")   *)
(* the journal (committed by each journal call), and the CLI answer file. *)
(*                                                                         *)
(* Promise: a paid worker call is launched at most once per reservation,   *)
(* and every launched call is charged exactly once in the checkpoint. An   *)
(* invalid answer gets one repair turn, itself a reserved and charged call. *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Models,     \* Length of the dispatch plan's model list (provider fallback).
    MaxCrashes  \* Bound on process crashes.

\* Reservation identities. reserve() draws a fresh uuid4 on every run, and it runs
\* at most once per model, once for the repair turn and once per crash.
Ids == 1..(Models + 1 + MaxCrashes)

NoId == 0

NoAnswer == 0
Ran == 10
Invalid == 11
Quota == 12
Failed == 13
Cap == 14
Interrupted == 15
Outcomes == {Ran, Invalid, Quota, Failed, Cap}

VARIABLES
    journal,    \* worker_attempt row: absent, NULL, X'', a WorkerResult, or JSON null
    result,     \* the outcome stored by finish(), or interrupted for JSON null
    answer,     \* a whole recoverable CLI answer, or none
    launched,   \* worker calls made for each id (the paid effect)
    node,       \* checkpoint: next dispatch node, "reserve", "reconcile" or "done"
    reservation,\* checkpoint: state["reservation"] id, or NoId
    index,      \* checkpoint: state["index"], the model being tried
    charges,    \* checkpoint: attempt records per id in state["attempts"]
    repaired,   \* checkpoint: "repair" in state, the one repair turn granted
    pc,         \* process: the step about to run inside the current node
    local,      \* process: id drawn by this reserve run, or the outcome read by reconcile
    skillsExported, \* process: DispatchRun.worker_plan has been cached
    crashes

vars == <<journal, result, answer, launched, node, reservation, index, charges, repaired, pc, local, skillsExported, crashes>>

Init ==
    /\ journal = [i \in Ids |-> "none"]
    /\ result = [i \in Ids |-> NoAnswer]
    /\ answer = [i \in Ids |-> NoAnswer]
    /\ launched = [i \in Ids |-> 0]
    /\ node = "reserve"
    /\ reservation = NoId
    /\ index = 0
    /\ charges = [i \in Ids |-> 0]
    /\ repaired = FALSE
    /\ pc = "reserve.export"
    /\ local = NoId
    /\ skillsExported = FALSE
    /\ crashes = 0

(* reserve(): skill_quote() succeeds before reserve_share() writes to the journal. *)
ReserveExport ==
    /\ pc = "reserve.export"
    /\ pc' = "reserve.insert"
    /\ skillsExported' = TRUE
    /\ UNCHANGED <<journal, result, answer, launched, node, reservation, index, charges, repaired, local, crashes>>

(* An unavailable pin halts before insert or send. *)
SkillMissing ==
    /\ pc \in {"reserve.export", "launch.check"}
    /\ ~skillsExported
    /\ pc' = "skill_missing"
    /\ UNCHANGED <<journal, result, answer, launched, node, reservation, index, charges, repaired, local, skillsExported, crashes>>

(* On Ready, reserve() skips the export and insert if it has a saved reservation. *)
Ready ==
    /\ pc = "skill_missing"
    /\ pc' = IF reservation = NoId THEN "reserve.export" ELSE "reconcile.read"
    /\ UNCHANGED <<journal, result, answer, launched, node, reservation, index, charges, repaired, local, skillsExported, crashes>>

(* reserve(): journal.reserve(identity) runs before the node returns. *)
ReserveInsert ==
    /\ pc = "reserve.insert"
    /\ \E i \in Ids :
        /\ journal[i] = "none"
        /\ journal' = [journal EXCEPT ![i] = "reserved"]
        /\ local' = i
    /\ pc' = "reserve.commit"
    /\ UNCHANGED <<result, answer, launched, node, reservation, index, charges, repaired, skillsExported, crashes>>

(* The reserve node's update is checkpointed with the reservation. *)
ReserveCommit ==
    /\ pc = "reserve.commit"
    /\ node' = "reconcile"
    /\ reservation' = local
    /\ pc' = "reconcile.read"
    /\ local' = NoId
    /\ UNCHANGED <<journal, result, answer, launched, index, charges, repaired, skillsExported, crashes>>

(* Reconcile reads the journal before opening a file. The issue lock guarantees that
   a child which survived the crash has stopped writing. *)
ReconcileRead ==
    /\ pc = "reconcile.read"
    /\ LET i == reservation IN
        \/ /\ journal[i] = "reserved"
           /\ pc' = "launch.check"
           /\ local' = NoId
        \/ /\ journal[i] = "sent"
           /\ pc' = "reconcile.answer"
           /\ local' = NoId
        \/ /\ journal[i] \in {"finished", "unresolved"}
           /\ pc' = "reconcile.cleanup"
           /\ local' = result[i]
    /\ UNCHANGED <<journal, result, answer, launched, node, reservation, index, charges, repaired, skillsExported, crashes>>

ReconcileAnswer ==
    /\ pc = "reconcile.answer"
    /\ local' = IF answer[reservation] = NoAnswer THEN Interrupted ELSE answer[reservation]
    /\ pc' = "recover.finish"
    /\ UNCHANGED <<journal, result, answer, launched, node, reservation, index, charges, repaired, skillsExported, crashes>>

(* launch(): a moved plan or a changed worktree halts before send, uncharged. *)
LaunchCheck ==
    /\ pc = "launch.check"
    /\ \/ /\ pc' = "launch.send"
          /\ skillsExported' = TRUE
          /\ UNCHANGED <<node, reservation>>
       \/ /\ pc' = "done"
          /\ node' = "done"
          /\ reservation' = NoId
          /\ UNCHANGED skillsExported
    /\ UNCHANGED <<journal, result, answer, launched, index, charges, repaired, local, crashes>>

(* journal.send(): UPDATE ... SET evidence = X'' WHERE id = ? AND evidence IS NULL. *)
(* Any other row raises, which ends the process like a crash.                       *)
LaunchSend ==
    /\ pc = "launch.send"
    /\ journal[reservation] = "reserved"
    /\ journal' = [journal EXCEPT ![reservation] = "sent"]
    /\ pc' = "launch.call"
    /\ UNCHANGED <<result, answer, launched, node, reservation, index, charges, repaired, local, skillsExported, crashes>>

(* self.handler(...): model the paid effect and the answer the CLI can leave when
   the lock becomes available. A killed CLI and an adapter without capture both
   leave no recoverable answer. *)
LaunchCall ==
    /\ pc = "launch.call"
    /\ launched' = [launched EXCEPT ![reservation] = @ + 1]
    /\ \E kind \in Outcomes :
        /\ local' = kind
        /\ answer' \in { [answer EXCEPT ![reservation] = kind], answer }
                       \cup (IF kind = Failed THEN {[answer EXCEPT ![reservation] = Ran]} ELSE {})
    /\ pc' = "launch.finish"
    /\ UNCHANGED <<journal, result, node, reservation, index, charges, repaired, skillsExported, crashes>>

(* journal.finish(): the result is stored before reconcile charges it. *)
LaunchFinish ==
    /\ pc \in {"launch.finish", "recover.finish"}
    /\ journal' = [journal EXCEPT ![reservation] =
        IF local = Interrupted THEN "unresolved" ELSE "finished"]
    /\ result' = [result EXCEPT ![reservation] = local]
    /\ pc' = IF pc = "recover.finish" THEN "recover.cleanup" ELSE "reconcile.cleanup"
    /\ UNCHANGED <<answer, launched, node, reservation, index, charges, repaired, local, skillsExported, crashes>>

(* File removal follows the durable result or no-result disposition. *)
ReconcileCleanup ==
    /\ pc \in {"reconcile.cleanup", "recover.cleanup"}
    /\ answer' = [answer EXCEPT ![reservation] = NoAnswer]
    /\ pc' = "reconcile.charge"
    /\ UNCHANGED <<journal, result, launched, node, reservation, index, charges, repaired, local, skillsExported, crashes>>

(* reconcile() returns attempts [record] with reservation None in one checkpointed update. *)
(* A quota outcome with models left falls back to reserve with index + 1. The first      *)
(* invalid answer sets repair in that same update and returns to reserve on the same     *)
(* model for the repair turn. A second invalid answer halts with invalid_output.         *)
ReconcileCharge ==
    /\ pc = "reconcile.charge"
    /\ charges' = [charges EXCEPT ![reservation] = @ + 1]
    /\ reservation' = NoId
    /\ local' = NoId
    /\ CASE local = Quota /\ index + 1 < Models ->
             /\ node' = "reserve"
             /\ index' = index + 1
             /\ pc' = "reserve.export"
             /\ UNCHANGED repaired
          [] local = Invalid /\ ~repaired ->
             /\ node' = "reserve"
             /\ repaired' = TRUE
             /\ pc' = "reserve.export"
             /\ UNCHANGED index
          [] OTHER ->
             /\ node' = "done"
             /\ pc' = "done"
             /\ UNCHANGED <<index, repaired>>
    /\ UNCHANGED <<journal, result, answer, launched, skillsExported, crashes>>

(* A crash drops the process. The runner resumes at the checkpointed node. *)
Crash ==
    /\ pc \notin {"done", "skill_missing"}
    /\ crashes < MaxCrashes
    /\ crashes' = crashes + 1
    /\ local' = NoId
    /\ skillsExported' = FALSE
    /\ pc' = CASE node = "reserve"   -> "reserve.export"
               [] node = "reconcile" -> "reconcile.read"
               [] OTHER              -> "done"
    /\ UNCHANGED <<journal, result, answer, launched, node, reservation, index, charges, repaired>>

Done ==
    /\ pc = "done"
    /\ UNCHANGED vars

Next ==
    \/ ReserveExport \/ SkillMissing \/ Ready
    \/ ReserveInsert \/ ReserveCommit \/ ReconcileRead \/ ReconcileAnswer \/ LaunchCheck
    \/ LaunchSend \/ LaunchCall \/ LaunchFinish \/ ReconcileCleanup \/ ReconcileCharge
    \/ Crash \/ Done

(* Termination assumes Ready is added and the pin eventually becomes available. *)
Spec == Init /\ [][Next]_vars /\ WF_vars(Next /\ ~Crash)
        /\ SF_vars(ReserveExport) /\ SF_vars(LaunchCheck)

-----------------------------------------------------------------------------
(* Properties *)

TypeOK ==
    /\ journal \in [Ids -> {"none", "reserved", "sent", "finished", "unresolved"}]
    /\ answer \in [Ids -> Outcomes \cup {NoAnswer}]
    /\ launched \in [Ids -> 0..2]
    /\ node \in {"reserve", "reconcile", "done"}
    /\ reservation \in (IF node = "reconcile" THEN Ids ELSE {NoId})
    /\ charges \in [Ids -> 0..2]
    /\ repaired \in BOOLEAN
    /\ skillsExported \in BOOLEAN

(* The paid worker call runs at most once for each reservation. *)
LaunchedAtMostOnce == \A i \in Ids : launched[i] <= 1

(* Every launched call is charged when the dispatch ends, so no paid call goes unbilled. *)
LaunchedIsCharged == pc = "done" => \A i \in Ids : launched[i] = 1 => charges[i] = 1

(* No call is charged twice, so a resume never bills again. *)
ChargedAtMostOnce == \A i \in Ids : charges[i] <= 1

(* Only a launched or possibly launched call is charged: never a reservation that was not sent. *)
ChargedWasSent == \A i \in Ids : charges[i] > 0 => journal[i] \in {"finished", "unresolved"}

(* Recovery journals a whole answer before discarding it. A normal return can
   instead journal a failure even with a success envelope, using its exit status. *)
WholeAnswerIsJournaled ==
    pc = "recover.cleanup" /\ answer[reservation] # NoAnswer =>
        journal[reservation] = "finished" /\ result[reservation] = answer[reservation]

(* A stored receipt wins even if the remaining answer file differs. *)
ChargeUsesJournal ==
    pc = "reconcile.charge" => local = result[reservation]

(* Halting and waking preserve the exact reservation (including NoId) and its effects. *)
SkillHaltPreservesAttempt ==
    [][(pc = "skill_missing" \/ pc' = "skill_missing") =>
        UNCHANGED <<reservation, journal, launched, charges>>]_vars

(* The dispatch always ends. *)
Ends == <> (pc = "done")
=============================================================================
