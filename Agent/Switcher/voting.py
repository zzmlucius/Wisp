"""LAPS-inspired confirmation of foreground rescues in the preloaded dual-pressure Agent."""
# Single-tick votes corroborate an existing rescue proposal rather than create independent actions.
from Agent.Model.features import window_vector
from Agent.Model.outcomes.dual_pressure import short_vector
from Agent.Model.scoring import ScoredWindow
from .mapping import Gate, NS, select
from .switcher import Switcher


# Candidate parameters for Wisp, not classifier probabilities or constants from LAPS.
RULE = 'rescue-vote-v1'
DECAY = .6
MIN_VOTE = .50
MIN_MEAN = .65


def settings():
    return dict(rule=RULE, decay=DECAY, threshold=MIN_VOTE, minimum_mean=MIN_MEAN, ticks=2)


# Both constituent ticks must independently support the already proposed rescue.
def corroborate(predictor, samples, window, target, bounds, config):
    """The trained two-second head must already recommend this action on its own.

    Check whether both constituent ticks also support it. The single-tick
    queries are a consistency check only, never independent switch proposals.
    """
    current = window.current
    raw = select(window, config)
    if raw['predicted_policy'] != target or raw['reason'] != 'foreground_rescue':
        return dict(accepted=False, reason='raw_disagrees')
    ticks = list(samples)[-2:]
    obs = predictor.schema['observation']
    single = dict(obs, window=dict(obs['window'], samples=1, duration_s=1))
    _, span = short_vector(current, ticks, obs, bounds)
    if span != (window.start_ns, window.end_ns):
        return dict(accepted=False, reason='different_window')
    vectors, spans = zip(*(window_vector(current, [s], single, bounds=bounds) for s in ticks))
    estimates = predictor.short.score_many([current, current], vectors)
    votes = []
    for actions, times in zip(estimates, spans, strict=True):
        tick = ScoredWindow(current, *times, 'outcomes', actions)
        choice = select(tick, config)
        o = actions[target]
        if (choice['predicted_policy'] != target or choice['reason'] != 'foreground_rescue'
                or o is None or o.source != 'model' or o.rescue <= MIN_VOTE):
            return dict(accepted=False, reason='weak_or_unsafe_tick')
        votes.append(o.rescue)
    old, new = votes
    confidence = (DECAY * old + new) / (DECAY + 1)
    return dict(accepted=confidence >= MIN_MEAN, votes=votes, weighted_rescue=confidence,
                reason='confirmed' if confidence >= MIN_MEAN else 'low_weighted_rescue')


class VoteGate(Gate):
    """Keep the original filter and its fallback path intact in every epoch."""

    def __init__(self, config, predictor, samples, *, initial):
        if predictor.model_name != 'dual-pressure' or config.confirmations != 2:
            raise ValueError('Voting requires dual-pressure and two-window confirmation')
        super().__init__(config, initial=initial)
        self.predictor, self.samples = predictor, samples

    # Accelerated voting may shorten confirmation, but cannot bypass a post-switch residence.
    def evaluate(self, prediction, current, since, now, *, confirmed_ns=None):
        action, reply = super().evaluate(prediction, current, since, now, confirmed_ns=confirmed_ns)
        reply['decision_rule'] = RULE
        if (action != 'wait_second' or not isinstance(prediction, ScoredWindow)
                or reply['reason'] != 'foreground_rescue' or prediction.history_s != 2
                or prediction.source != 'model'):
            return action, reply
        confirmed = since if confirmed_ns is None else confirmed_ns
        if not self.initial and now - confirmed < self.config.residence_s * NS:
            return action, reply
        try:
            vote = corroborate(self.predictor, self.samples, prediction, reply['predicted_policy'],
                               (max(since, confirmed), now), self.config)
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            vote = dict(accepted=False, reason='unusable_vote', error=str(exc))
        # Preserve the logged number of model windows. Two corroborating ticks
        # do not count as two complete model windows.
        reply['vote'] = vote
        return ('ready' if vote['accepted'] else action), reply


class VotingSwitcher(Switcher):
    def __init__(self, controller, log_path, *, mapping, predictor):
        self.predictor = predictor
        super().__init__(controller, log_path, mapping=mapping)

    def _record(self, policy, state, *, initial=False):
        super()._record(policy, state, initial=initial)
        self.gate = VoteGate(self.mapping, self.predictor, self.samples, initial=initial)
