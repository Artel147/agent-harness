# проверяем расчёт итога корзины
from cart import order_total


# две футболки по 1000 со скидкой 10% = 1800
def test_total_with_quantity():
    assert order_total([(1000, 2)], 10) == 1800


# разные позиции: 500x3 + 250x2 без скидки = 2000
def test_total_without_discount():
    assert order_total([(500, 3), (250, 2)], 0) == 2000
