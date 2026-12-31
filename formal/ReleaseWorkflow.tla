--------------------------- MODULE ReleaseWorkflow ---------------------------
EXTENDS Naturals, Sequences

CONSTANTS MaxCommits, CheckRevision

Tasks == {"existing", "new"}
Clients == 1..2
Kinds == {"publish", "rollback"}
NoVersion == "none"
Versions == {"v1", "v2", "v3", "lowScore"}

TaskVersions(task) ==
    IF task = "existing" THEN Versions ELSE {"v1", "v2"}

InitialVersion(task) ==
    IF task = "existing" THEN "v1" ELSE NoVersion

Parent(version) ==
    CASE version = "v1" -> NoVersion
      [] version = "v3" -> "v2"
      [] OTHER         -> "v1"

\* Abstract gate result. lowScore has a passing mean but fails the critical sample floor.
GatePasses(version) == version # "lowScore"

VARIABLES active, history, pending

State == <<active, history, pending>>

NoRequest ==
    [kind |-> "idle", task |-> "existing", target |-> NoVersion,
     expected |-> NoVersion, seenRevision |-> 0]

TaskHistory(task, events) ==
    SelectSeq(events, LAMBDA event: event.task = task)

LastVersion(task, events) ==
    LET entries == TaskHistory(task, events)
    IN IF entries = <<>>
       THEN InitialVersion(task)
       ELSE entries[Len(entries)].target

WasActive(task, version, events) ==
    \/ version = InitialVersion(task)
    \/ \E index \in 1..Len(events):
           /\ events[index].task = task
           /\ events[index].target = version

Init ==
    /\ active = [task \in Tasks |-> InitialVersion(task)]
    /\ history = <<>>
    /\ pending = [client \in Clients |-> NoRequest]

Start(client, kind, task, target) ==
    /\ Len(history) < MaxCommits
    /\ pending[client] = NoRequest
    /\ pending' = [pending EXCEPT ![client] =
           [kind |-> kind, task |-> task, target |-> target,
            expected |-> active[task], seenRevision |-> Len(TaskHistory(task, history))]]
    /\ UNCHANGED <<active, history>>

CanCommit(request) ==
    LET task == request.task
        target == request.target
    IN /\ Len(history) < MaxCommits
       /\ target \in TaskVersions(task)
       /\ request.expected = active[task]
       /\ (~CheckRevision \/ request.seenRevision = Len(TaskHistory(task, history)))
       /\ IF request.kind = "publish"
          THEN /\ GatePasses(target)
               /\ Parent(target) = active[task]
          ELSE /\ active[task] # NoVersion
               /\ target # active[task]
               /\ WasActive(task, target, history)

Finish(client) ==
    LET request == pending[client]
    IN /\ request # NoRequest
       /\ pending' = [pending EXCEPT ![client] = NoRequest]
       /\ IF CanCommit(request)
          THEN /\ active' = [active EXCEPT ![request.task] = request.target]
               /\ history' = Append(history, request)
          ELSE UNCHANGED <<active, history>>

Next ==
    \E client \in Clients:
        \/ \E kind \in Kinds, task \in Tasks, target \in Versions:
               Start(client, kind, task, target)
        \/ Finish(client)

Spec == Init /\ [][Next]_State

RequestType ==
    [kind: Kinds, task: Tasks, target: Versions,
     expected: Versions \cup {NoVersion}, seenRevision: 0..MaxCommits]

TypeOK ==
    /\ active \in [Tasks -> Versions \cup {NoVersion}]
    /\ history \in Seq(RequestType)
    /\ Len(history) <= MaxCommits
    /\ pending \in [Clients -> RequestType \cup {NoRequest}]

HistoryMatchesActive ==
    /\ \A task \in Tasks: active[task] = LastVersion(task, history)
    /\ \A index \in 1..Len(history):
           LET event == history[index]
           IN event.expected = LastVersion(event.task, SubSeq(history, 1, index - 1))

ValidTransitions ==
    \A index \in 1..Len(history):
        LET event == history[index]
            before == SubSeq(history, 1, index - 1)
        IN /\ event.target \in TaskVersions(event.task)
           /\ IF event.kind = "publish"
              THEN /\ GatePasses(event.target)
                   /\ Parent(event.target) = event.expected
              ELSE /\ event.expected # NoVersion
                   /\ event.target # event.expected
                   /\ WasActive(event.task, event.target, before)

NoStaleCommit ==
    \A index \in 1..Len(history):
        LET event == history[index]
            before == SubSeq(history, 1, index - 1)
        IN event.seenRevision = Len(TaskHistory(event.task, before))

=============================================================================
