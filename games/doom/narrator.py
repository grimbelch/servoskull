"""Short in-character reactions to changes reported by the running game."""

from collections import deque
import random

from .bot import Player


class Narrator:
    def __init__(self, interval):
        self.interval = interval
        self.next_at = 0.0
        self.recent = deque(maxlen=8)

    def react(self, now, before: Player, after: Player, keys, enemy, stalled):
        if self.interval <= 0 or now < self.next_at:
            return ""
        if keys:
            color = next(iter(keys)).removesuffix("Card").lower()
            lines = [f"The {color} key is mine. Even here, the doors demand credentials.",
                     f"I have the {color} key. Now, where was that door?"]
        elif after.secretcount > before.secretcount:
            lines = ["A concealed chamber. My ocular implant earns its upkeep.",
                     "I found a secret passage. I shall leave it off the official map."]
        elif after.health > before.health + 8:
            lines = ["A welcome infusion of health. I was growing attached to this body.",
                     "The medicae supplies still work. Praise the Omnissiah."]
        elif after.armor >= before.armor + 20:
            lines = ["Armour acquired. I shall try to return it in one piece.",
                     "A blessed layer of armour between me and the local wildlife.",
                     "I have requisitioned this armour. The paperwork can wait."]
        elif after.health < before.health and after.health < 35:
            lines = [f"Health at {int(after.health)} percent. I am running out of marine."]
        elif after.selected_weapon != before.selected_weapon and after.selected_weapon == 3:
            lines = ["A shotgun. The machine spirit sounds pleased.",
                     "I shall take the shotgun. Its previous owner has retired."]
        elif after.killcount > before.killcount:
            count = int(after.killcount)
            lines = [f"That makes {count} in this sector. I am keeping a very small ledger.",
                     "Another soul excused from further duties.",
                     "One less objection to my presence on Phobos.",
                     "I believe that settles our theological dispute."]
        elif after.health < before.health - 3:
            lines = ["That struck something important. Fortunately, it was organic.",
                     "That hurt. Remind me why I wanted a body.",
                     "Damage registered. I would like to file a complaint with the architect."]
        elif enemy == "BaronOfHell":
            lines = ["A Baron of Hell. At last, someone from management.",
                     "I shall keep circling. The Baron is rather quick for his size."]
        elif enemy == "DoomImp":
            lines = ["An imp on my auspex. I see it has brought its own lighting.",
                     "Another imp. I can smell the sulphur, and I have no nose."]
        elif enemy in ("ZombieMan", "ShotgunGuy"):
            lines = ["I see the garrison is still on duty. Technically.",
                     "That uniform was last issued to the living."]
        elif enemy in ("Demon", "Spectre"):
            lines = ["Teeth. An alarming quantity of teeth."]
        elif stalled >= 4:
            lines = ["I am negotiating with the local machinery. It is taking its time."]
        else:
            return ""
        choices = [line for line in lines if line not in self.recent]
        if not choices:
            return ""
        self.next_at = now + self.interval
        line = random.choice(choices)
        self.recent.append(line)
        return line
