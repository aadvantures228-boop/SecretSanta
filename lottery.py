from secrets import SystemRandom


def draw_cycle(ids):
    order = list(ids)
    if len(order) < 3 or len(set(order)) != len(order):
        raise ValueError('At least three distinct participants are required')
    SystemRandom().shuffle(order)
    return dict(zip(order, order[1:] + order[:1]))
