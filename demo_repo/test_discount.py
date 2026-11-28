# подключаем функцию, которую проверяем
from discount import apply_discount


# скидка 10% на товар за 1000 рублей
def test_ten_percent():
    # ждём цену 900 рублей
    assert apply_discount(1000, 10) == 900


# товар без скидки
def test_no_discount():
    # цена не должна измениться
    assert apply_discount(500, 0) == 500


# скидка 100% -- товар бесплатный
def test_full_discount():
    assert apply_discount(750, 100) == 0
