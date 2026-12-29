"""Asked "Is this a robot?", the shop's agent answered "No, I'm Lena's virtual assistant" (29.12.2026): its instructions
named a job and never said what it is. The wording was checked on 18 live answers; here it only has to stay in."""
from opencounter import shopper


def test_the_agent_is_told_to_say_it_is_an_ai():
    assert "You are an AI, not a person." in shopper.SYSTEM
    assert "first words of the answer" in shopper.SYSTEM
