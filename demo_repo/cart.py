# корзина: считаем итог заказа со скидкой
from discount import apply_discount


# итог заказа: items -- список пар (цена, количество), percent -- скидка в %
def order_total(items, percent):
    total = 0
    for price, qty in items:
        # применяем скидку к позиции и добавляем в итог
        total += apply_discount(price, percent)
    return round(total, 2)
