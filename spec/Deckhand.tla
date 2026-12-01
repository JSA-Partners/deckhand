---- MODULE Deckhand ----
EXTENDS Naturals, FiniteSets, TLC

CONSTANTS Stories, Engines, Cap, MaxHead, Broken

None == "none"
Authors == {"person", "agent"}
Heads == 1..MaxHead

VARIABLES mapVersion, approval, assignee, cachedAssignee, builder, hand, head, reviewed, checked,
          signed, signer, ready, merged, rounds, proceeded, writing, records, decisions

vars == <<mapVersion, approval, assignee, cachedAssignee, builder, hand, head, reviewed, checked,
          signed, signer, ready, merged, rounds, proceeded, writing, records, decisions>>

build == <<hand, head, reviewed, checked, signed, signer, ready, merged, rounds, proceeded>>
claim == <<assignee, cachedAssignee, builder>>
ensure == <<writing, records>>

Unless(guard, condition) == guard \in Broken \/ condition

Void(s) == /\ signed' = [signed EXCEPT ![s] = 0]
           /\ signer' = [signer EXCEPT ![s] = None]
           /\ ready' = [ready EXCEPT ![s] = 0]

Handover(s, p) == IF assignee[s] = p
                  THEN UNCHANGED <<builder, signed, signer, ready>>
                  ELSE builder' = [builder EXCEPT ![s] = None] /\ Void(s)

Init == /\ mapVersion = 0
        /\ approval = 0
        /\ assignee = [s \in Stories |-> None]
        /\ cachedAssignee = [e \in Engines |-> [s \in Stories |-> None]]
        /\ builder = [s \in Stories |-> None]
        /\ hand = [s \in Stories |-> 0]
        /\ head = [s \in Stories |-> 0]
        /\ reviewed = [s \in Stories |-> 0]
        /\ checked = [s \in Stories |-> 0]
        /\ signed = [s \in Stories |-> 0]
        /\ signer = [s \in Stories |-> None]
        /\ ready = [s \in Stories |-> 0]
        /\ merged = [s \in Stories |-> FALSE]
        /\ rounds = [s \in Stories |-> 0]
        /\ proceeded = [s \in Stories |-> FALSE]
        /\ writing = "todo"
        /\ records = {}
        /\ decisions = {}

Plan == /\ mapVersion < MaxHead
        /\ mapVersion' = mapVersion + 1
        /\ UNCHANGED <<approval, decisions, claim, build, ensure>>

Approve == /\ mapVersion > 0
           /\ approval # mapVersion
           /\ approval' = mapVersion
           /\ decisions' = decisions \cup {"person"}
           /\ UNCHANGED <<mapVersion, claim, build, ensure>>

Claim(e, s) == /\ ~merged[s]
               /\ cachedAssignee[e][s] = None
               /\ assignee' = [assignee EXCEPT ![s] = e]
               /\ cachedAssignee' = [cachedAssignee EXCEPT ![e][s] = e]
               /\ Handover(s, e)
               /\ UNCHANGED <<mapVersion, approval, decisions, hand, head, reviewed, checked, merged, rounds,
                              proceeded, ensure>>

Reassign(s, p) == /\ ~merged[s]
                  /\ assignee[s] # p
                  /\ assignee' = [assignee EXCEPT ![s] = p]
                  /\ Handover(s, p)
                  /\ UNCHANGED <<mapVersion, approval, decisions, cachedAssignee, hand, head, reviewed, checked,
                                 merged, rounds, proceeded, ensure>>

StartHand(e, s) == /\ builder[s] = None
                   /\ cachedAssignee[e][s] = e
                   /\ Unless("fresh", assignee[s] = e)
                   /\ mapVersion > 0
                   /\ Unless("approval", approval = mapVersion)
                   /\ hand' = [hand EXCEPT ![s] = mapVersion]
                   /\ builder' = [builder EXCEPT ![s] = e]
                   /\ UNCHANGED <<mapVersion, approval, decisions, assignee, cachedAssignee, ensure, head, reviewed, checked, signed,
                                  signer, ready, merged, rounds, proceeded>>

Commit(s) == /\ builder[s] # None
             /\ ~merged[s]
             /\ \E h \in Heads \ {head[s]} : head' = [head EXCEPT ![s] = h]
             /\ reviewed' = [reviewed EXCEPT ![s] = 0]
             /\ checked' = [checked EXCEPT ![s] = 0]
             /\ Void(s)
             /\ UNCHANGED <<mapVersion, approval, decisions, claim, ensure, hand, merged, rounds, proceeded>>

Review(s) == /\ head[s] # 0
             /\ ~merged[s]
             /\ reviewed[s] # head[s]
             /\ Unless("cap", rounds[s] < Cap)
             /\ reviewed' = [reviewed EXCEPT ![s] = head[s]]
             /\ \E p1 \in BOOLEAN : rounds' = [rounds EXCEPT ![s] = IF p1 /\ @ <= Cap THEN @ + 1 ELSE @]
             /\ UNCHANGED <<mapVersion, approval, decisions, claim, ensure, hand, head, checked, signed, signer,
                            ready, merged, proceeded>>

Proceed(s) == /\ rounds[s] >= Cap
              /\ rounds' = [rounds EXCEPT ![s] = 0]
              /\ proceeded' = [proceeded EXCEPT ![s] = TRUE]
              /\ decisions' = decisions \cup {"person"}
              /\ UNCHANGED <<mapVersion, approval, claim, ensure, hand, head, reviewed, checked, signed, signer,
                             ready, merged>>

Check(s) == /\ head[s] # 0
            /\ ~merged[s]
            /\ checked[s] # head[s]
            /\ \/ /\ checked' = [checked EXCEPT ![s] = head[s]]
                  /\ UNCHANGED <<signed, signer, ready>>
               \/ /\ checked' = [checked EXCEPT ![s] = 0]
                  /\ IF signed[s] = head[s] THEN Void(s) ELSE UNCHANGED <<signed, signer, ready>>
            /\ UNCHANGED <<mapVersion, approval, decisions, claim, ensure, hand, head, reviewed, merged, rounds,
                           proceeded>>

SignOff(p, s) == /\ head[s] # 0
                 /\ ~merged[s]
                 /\ cachedAssignee[p][s] = p
                 /\ Unless("fresh", assignee[s] = p)
                 /\ signed[s] # head[s]
                 /\ signed' = [signed EXCEPT ![s] = head[s]]
                 /\ signer' = [signer EXCEPT ![s] = p]
                 /\ decisions' = decisions \cup {"person"}
                 /\ UNCHANGED <<mapVersion, approval, claim, ensure, hand, head, reviewed, checked, ready, merged,
                                rounds, proceeded>>

MarkReady(s) == /\ head[s] # 0
                /\ ~merged[s]
                /\ ready[s] = 0
                /\ Unless("signoff", signed[s] = head[s] /\ reviewed[s] = head[s] /\ checked[s] = head[s]
                                      /\ signer[s] = assignee[s])
                /\ ready' = [ready EXCEPT ![s] = head[s]]
                /\ UNCHANGED <<mapVersion, approval, decisions, claim, ensure, hand, head, reviewed, checked, signed,
                               signer, merged, rounds, proceeded>>

Merge(s) == /\ ready[s] # 0
            /\ ready[s] = head[s]
            /\ ~merged[s]
            /\ merged' = [merged EXCEPT ![s] = TRUE]
            /\ UNCHANGED <<mapVersion, approval, decisions, claim, ensure, hand, head, reviewed, checked, signed,
                           signer, ready, rounds, proceeded>>

Decide(who) == /\ Unless("person", who = "person")
               /\ decisions' = decisions \cup {who}
               /\ UNCHANGED <<mapVersion, approval, claim, build, ensure>>

Write == /\ writing = "todo"
         /\ Unless("ensure", records = {})
         /\ records' = records \cup {Cardinality(records) + 1}
         /\ writing' \in {"done", "crashed"}
         /\ UNCHANGED <<mapVersion, approval, decisions, claim, build>>

Retry == /\ writing = "crashed"
         /\ writing' = "done"
         /\ records' = IF Unless("ensure", records = {}) THEN records \cup {Cardinality(records) + 1} ELSE records
         /\ UNCHANGED <<mapVersion, approval, decisions, claim, build>>

Next == \/ Plan
        \/ Approve
        \/ \E e \in Engines, s \in Stories : Claim(e, s) \/ StartHand(e, s) \/ SignOff(e, s)
        \/ \E s \in Stories, p \in Engines \cup {None} : Reassign(s, p)
        \/ \E s \in Stories : Commit(s) \/ Review(s) \/ Proceed(s) \/ Check(s) \/ MarkReady(s) \/ Merge(s)
        \/ \E who \in Authors : Decide(who)
        \/ Write
        \/ Retry

Spec == Init /\ [][Next]_vars

Symmetry == Permutations(Stories) \cup Permutations(Engines)

ApprovedBeforeBuild == \A s \in Stories : hand[s] <= approval
ReadyOnlySignedReviewed == \A s \in Stories : ready[s] # 0 => signed[s] = ready[s] /\ reviewed[s] = ready[s] /\ checked[s] = ready[s]
PersonOnlyDecides == decisions \subseteq {"person"}
RerunsConverge == Cardinality(records) <= 1
OneClaimWins == \A s \in Stories : builder[s] \in {None, assignee[s]} /\ signer[s] \in {None, assignee[s]}
RoundsBounded == \A s \in Stories : rounds[s] <= Cap
====
