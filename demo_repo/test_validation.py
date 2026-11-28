# критерий приёмки: скидка за пределами 0..100% должна отклоняться
import pytest

from discount import apply_discount


# отрицательная скидка -- это наценка, так быть не должно
def test_negative_percent_rejected():
    with pytest.raises(ValueError):
        apply_discount(1000, -5)


# скидка больше 100% уводит цену в минус
def test_over_hundred_percent_rejected():
    with pytest.raises(ValueError):
        apply_discount(1000, 150)
