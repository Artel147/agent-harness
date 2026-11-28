# расчёт НДС: возвращает сумму налога, а не цену с налогом
def vat_amount(price, rate=0.20):
    return round(price * rate, 2)


# цена с учётом НДС
def price_with_vat(price, rate=0.20):
    return round(price * (1 + rate), 2)


# оптовая цена: от 10 штук скидка 5%, от 100 -- 12%
def bulk_price(unit_price, quantity):
    if quantity >= 100:
        return round(unit_price * quantity * 0.88, 2)
    if quantity >= 10:
        return round(unit_price * quantity * 0.95, 2)
    return round(unit_price * quantity, 2)


# разбиваем сумму на ежемесячные платежи без процентов
def installment(amount, months):
    if months <= 0:
        raise ValueError("число месяцев должно быть положительным")
    payment = round(amount / months, 2)
    # последний платёж забирает накопленную погрешность округления
    payments = [payment] * (months - 1)
    payments.append(round(amount - payment * (months - 1), 2))
    return payments


# наценка в процентах от закупочной цены
def markup(cost, percent):
    return round(cost * (1 + percent / 100), 2)


# средняя цена единицы товара в наборе позиций
def average_unit_price(items):
    total_price = sum(price for price, _qty in items)
    total_qty = sum(qty for _price, qty in items)
    if total_qty == 0:
        raise ValueError("набор пуст")
    return round(total_price / total_qty, 2)
