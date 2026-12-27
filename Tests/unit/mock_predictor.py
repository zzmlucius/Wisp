'''Test entry only. Mock recommendations; auto changes the actual Linux scheduler.'''
from Agent.Model.features import INDICATOR_REGISTRY, UnusableWindow, window_vector
from Agent.Model.pairwise.rules import pair_schema
from Agent.main import main


class MockPredictor:
    model_name = 'mock-cycle-NOT-a-trained-model'
    targets = ('scx_lavd', 'scx_bpfland', 'scx_rusty', 'default')

    def __init__(self):
        self.schema = pair_schema(INDICATOR_REGISTRY)
        self.index = 0

    def predict_policy(self, current_policy, samples, *, bounds=None):
        try:
            _, (left, right) = window_vector(current_policy, samples, self.schema['observation'],
                                             bounds=bounds, skip_unusable=True)
        except UnusableWindow as exc:
            return dict(predicted_policy=None, reason='mock: ' + str(exc))
        if self.index < len(self.targets) and current_policy == self.targets[self.index]:
            self.index += 1
        target = self.targets[self.index] if self.index < len(self.targets) else 'default'
        return dict(predicted_policy=target, window_start_ns=left, window_end_ns=right,
                    reason='mock: scripted cycle, not a model prediction')


if __name__ == '__main__':
    main(mock=MockPredictor())
