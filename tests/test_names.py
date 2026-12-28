from swarm.names import NAMES, agent_name


def test_every_agent_of_a_job_has_its_own_name():
    names = [agent_name(i) for i in range(3 * len(NAMES))]
    assert len(set(names)) == len(names) and names[0] == "Flint" and names[len(NAMES)] == "Flint-2"
    assert all(n.replace("-", "").isalnum() for n in names)         # they are part of the web app's addresses
