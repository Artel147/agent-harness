# программа лояльности: баллы за покупки и их списание

# сколько баллов начислить за сумму покупки: 1 балл за каждые 100 рублей
def earn_points(amount):
    if amount < 0:
        raise ValueError("сумма покупки не может быть отрицательной")
    return int(amount // 100)


# максимум баллов, которые можно списать: не больше 30% суммы чека
def max_redeem(points_balance, amount):
    limit = int(amount * 0.30)
    return min(points_balance, limit)


# применяем списание баллов к сумме чека (1 балл = 1 рубль)
def apply_points(amount, points):
    if points < 0:
        raise ValueError("баллы не могут быть отрицательными")
    return round(max(0.0, amount - points), 2)


# статус клиента по накопленным баллам
def tier(points_balance):
    if points_balance >= 10000:
        return "platinum"
    if points_balance >= 3000:
        return "gold"
    if points_balance >= 1000:
        return "silver"
    return "basic"


# множитель начисления по статусу
def earn_multiplier(tier_name):
    return {"basic": 1.0, "silver": 1.2, "gold": 1.5, "platinum": 2.0}.get(tier_name, 1.0)


# сколько баллов сгорит при неактивности: 10% в месяц без покупок
def expire_points(points_balance, months_inactive):
    if months_inactive <= 0:
        return 0
    burned = int(points_balance * min(months_inactive, 12) * 0.10)
    return min(burned, points_balance)
